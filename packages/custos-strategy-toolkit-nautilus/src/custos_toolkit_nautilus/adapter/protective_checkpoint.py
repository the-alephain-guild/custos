"""The durable checkpoint of strategy-priced slot stops: its format and its file.

A process that stops unexpectedly keeps nothing of its slot bookkeeping, and a cache
rebuilt from the venue knows only the orders still open. So whoever runs the strategy
gives it a local directory, and the toolkit keeps one file there per strategy, written
whole and atomically every time the slot state changes. On restart the file says
which slots each position had, what their entries cost and which orders were theirs.

This module holds the format, the directory and file checks, the atomic write and the
single-writer lock. It decides nothing about trading.

The format: a header (format version, strategy id, owner digest, write sequence, time
written, the strategy-wide cycle floor) and one section per instrument. Quantities and
prices are decimal strings. A file that is not this format, another version, or
another strategy's, is refused as a whole (``CheckpointUnreadable``).

The file is written to a temporary file of its own (a fresh random name, created
exclusively, mode 0600), synced, renamed over the old one and the directory synced.
A crash at any point leaves the old file or the new one. A file is only read through
a descriptor opened without following links, and only if that descriptor is a regular
file owned by this process's user and writable by nobody else; the directory and every
directory above it must be real directories owned by this user or root and writable by
nobody else, except a parent owned by root with the sticky bit set.

The writer holds the directory open (``CheckpointDirectory``) and reaches its files
only through that descriptor: the lock, every read and every write land in the
directory that was checked and locked, even if its path is later made to name another.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import secrets
import stat
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal, cast

FORMAT_VERSION = 1
CHECKPOINT_NAME = "protective-slots.json"
LOCK_NAME = "protective-slots.lock"
_TEMPORARY_SUFFIX = ".tmp"

# Venues whose adapter fails the node's start when the start-up reconciliation query
# fails, so a node that started with reconciliation on has seen their real state.
RECONCILIATION_CONFIRMING_VENUES = frozenset({"binance_perpetual"})

SectionState = Literal["flat", "open", "quarantined"]
OrderState = Literal["live", "superseded", "retired"]
UnreadableKind = Literal["unreadable", "version", "strategy", "owner"]

_SECTION_STATES: frozenset[str] = frozenset({"flat", "open", "quarantined"})
_ORDER_STATES: frozenset[str] = frozenset({"live", "superseded", "retired"})
_ORDER_TYPES: frozenset[str] = frozenset({"STOP_MARKET", "MARKET"})
_SIDES: frozenset[str] = frozenset({"BUY", "SELL"})
_POSITION_SIDES: frozenset[str] = frozenset({"LONG", "SHORT"})
_SLOT_KINDS: frozenset[str] = frozenset({"position", "part"})
_COST_SOURCES: frozenset[str] = frozenset({"fills", "carried"})


class CheckpointError(Exception):
    """The checkpoint directory or file cannot be used."""


class CheckpointDirectoryError(CheckpointError):
    """The directory, or a file in it, does not meet the checks; ``reason`` says which."""

    def __init__(self, path: Path | str, reason: str) -> None:
        super().__init__(f"checkpoint path {path} refused: {reason}")
        self.path = str(path)
        self.reason = reason


class CheckpointDirectoryUnreadable(CheckpointDirectoryError):
    """The directory, one above it or a file in it could not be looked at: the system gave an
    error, access was denied, or the path is not there. No rule is known to be broken, and
    the same question may be answered later: once the disk answers, the volume is mounted
    or somebody put the permissions right. Nothing may be kept there until it is."""


# Errors that say what a path is, and so that it is unfit: a link where none may be, a file
# where a directory has to be, a name no directory has.
_UNFIT_ERRNOS = frozenset({errno.ELOOP, errno.ENOTDIR, errno.ENAMETOOLONG})


def _not_shown(path: Path, attempt: str, error: OSError) -> CheckpointDirectoryError:
    """What to raise for a path that could not be ``attempt``-ed."""
    kind = (
        CheckpointDirectoryError if error.errno in _UNFIT_ERRNOS else CheckpointDirectoryUnreadable
    )
    return kind(path, f"cannot be {attempt} ({error.strerror})")


class CheckpointLocked(CheckpointError):
    """Another writer holds the directory's lock."""


class CheckpointNotDurable(OSError):
    """The new file is in place, but the directory could not be synced after the
    rename: the file reads as the new version, and a crash may still bring back the
    old one."""


class CheckpointUnreadable(CheckpointError):
    """The file exists but is not a checkpoint of this strategy in this format."""

    def __init__(self, kind: UnreadableKind, detail: str) -> None:
        super().__init__(f"checkpoint refused ({kind}): {detail}")
        self.kind: UnreadableKind = kind
        self.detail = detail


# ---- the format ---------------------------------------------------------------------


@dataclass(frozen=True)
class OrderRecord:
    """A slot order not yet known to be finished, as the checkpoint keeps it.

    ``quantity`` is the order's quantity now (a venue may change it); ``leaves`` is
    its open quantity as the cache had it when the checkpoint was written.
    """

    order_id: str
    slot: str
    side: str
    order_type: str
    trigger_price: Decimal | None
    quantity: Decimal
    leaves: Decimal
    state: OrderState = "live"
    cancel_requested: bool = False


@dataclass(frozen=True)
class ReplacementRecord:
    """A slot's stop on its way to a new price."""

    slot: str
    incoming: str
    price: Decimal
    retiring: tuple[str, ...]
    accepted: bool = False
    abandoned: bool = False
    started_ns: int = 0
    queued_price: Decimal | None = None
    queued_loosen_reason: str | None = None


@dataclass(frozen=True)
class SlotRecord:
    """One slot: what it covers, what its own entries cost, and its price."""

    name: str
    kind: str
    quantity: Decimal
    entry_quantity: Decimal
    entry_average: Decimal
    fallback_average: Decimal
    carried_bound: Decimal | None
    carried_quantity: Decimal
    stop_price: Decimal | None
    cost_source: str


@dataclass(frozen=True)
class PositionRecord:
    """The position as the toolkit counts it. ``average`` is None when unknown."""

    side: str
    quantity: Decimal
    average: Decimal | None
    tick: Decimal | None


@dataclass(frozen=True)
class SectionRecord:
    """Everything kept for one instrument."""

    instrument_id: str
    state: SectionState
    position: PositionRecord | None = None
    cycle: int | None = None
    next_sequence: int = 0
    last_cycle: int = -1
    slots: tuple[SlotRecord, ...] = ()
    orders: tuple[OrderRecord, ...] = ()
    replacements: tuple[ReplacementRecord, ...] = ()
    intents: tuple[OrderRecord, ...] = ()
    guards: tuple[OrderRecord, ...] = ()
    quarantine_reason: str | None = None
    quarantined_at: str | None = None

    def without_snapshots(self) -> SectionRecord:
        """The section without what is read from the cache when written (open
        quantities): what the toolkit itself decided."""

        def strip(records: tuple[OrderRecord, ...]) -> tuple[OrderRecord, ...]:
            return tuple(replace(r, leaves=Decimal("0")) for r in records)

        return replace(
            self, orders=strip(self.orders), intents=strip(self.intents), guards=strip(self.guards)
        )


@dataclass(frozen=True)
class Checkpoint:
    """The whole file."""

    strategy_id: str
    owner: str
    cycle_floor: int = -1
    sections: tuple[SectionRecord, ...] = ()
    write_sequence: int = 0
    written_at: str = ""
    _by_instrument: dict[str, SectionRecord] = field(
        default_factory=dict, compare=False, repr=False
    )

    def __post_init__(self) -> None:
        seen: dict[str, SectionRecord] = {}
        for section in self.sections:
            if section.instrument_id in seen:
                raise ValueError(f"two sections for {section.instrument_id}")
            seen[section.instrument_id] = section
        object.__setattr__(self, "_by_instrument", seen)

    def section(self, instrument_id: str) -> SectionRecord | None:
        return self._by_instrument.get(instrument_id)

    def same_content(self, other: Checkpoint | None) -> bool:
        """Whether ``other`` says the same, whenever and however often it was written."""
        return (
            other is not None
            and self.strategy_id == other.strategy_id
            and self.owner == other.owner
            and self.cycle_floor == other.cycle_floor
            and self.sections == other.sections
        )


def _text(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _order_json(record: OrderRecord) -> dict[str, object]:
    return {
        "id": record.order_id,
        "slot": record.slot,
        "side": record.side,
        "type": record.order_type,
        "trigger_price": _text(record.trigger_price),
        "quantity": str(record.quantity),
        "leaves": str(record.leaves),
        "state": record.state,
        "cancel_requested": record.cancel_requested,
    }


def _replacement_json(record: ReplacementRecord) -> dict[str, object]:
    queued: dict[str, object] | None = None
    if record.queued_price is not None:
        queued = {
            "price": str(record.queued_price),
            "loosen_reason": record.queued_loosen_reason,
        }
    return {
        "slot": record.slot,
        "incoming": record.incoming,
        "price": str(record.price),
        "retiring": list(record.retiring),
        "accepted": record.accepted,
        "abandoned": record.abandoned,
        "started_ns": record.started_ns,
        "queued": queued,
    }


def _slot_json(record: SlotRecord) -> dict[str, object]:
    return {
        "name": record.name,
        "kind": record.kind,
        "quantity": str(record.quantity),
        "entry_quantity": str(record.entry_quantity),
        "entry_average": str(record.entry_average),
        "fallback_average": str(record.fallback_average),
        "carried_bound": _text(record.carried_bound),
        "carried_quantity": str(record.carried_quantity),
        "stop_price": _text(record.stop_price),
        "cost_source": record.cost_source,
    }


def _section_json(section: SectionRecord) -> dict[str, object]:
    position: dict[str, object] | None = None
    if section.position is not None:
        position = {
            "side": section.position.side,
            "quantity": str(section.position.quantity),
            "average": _text(section.position.average),
            "tick": _text(section.position.tick),
        }
    quarantine: dict[str, object] | None = None
    if section.state == "quarantined":
        quarantine = {"reason": section.quarantine_reason, "since": section.quarantined_at}
    return {
        "state": section.state,
        "quarantine": quarantine,
        "position": position,
        "cycle": section.cycle,
        "next_sequence": section.next_sequence,
        "last_cycle": section.last_cycle,
        "slots": [_slot_json(s) for s in section.slots],
        "orders": [_order_json(o) for o in section.orders],
        "replacements": [_replacement_json(r) for r in section.replacements],
        "intents": [_order_json(o) for o in section.intents],
        "guards": [_order_json(o) for o in section.guards],
    }


def encode_checkpoint(checkpoint: Checkpoint) -> bytes:
    """The file's bytes: UTF-8 JSON with sorted keys, so equal content is equal bytes."""
    document = {
        "format": FORMAT_VERSION,
        "strategy_id": checkpoint.strategy_id,
        "owner": checkpoint.owner,
        "write_sequence": checkpoint.write_sequence,
        "written_at": checkpoint.written_at,
        "cycle_floor": checkpoint.cycle_floor,
        "instruments": {s.instrument_id: _section_json(s) for s in checkpoint.sections},
    }
    return (json.dumps(document, sort_keys=True, indent=1) + "\n").encode("utf-8")


class _Malformed(Exception):
    pass


def _field(obj: Mapping[str, object], key: str) -> object:
    if key not in obj:
        raise _Malformed(f"missing {key}")
    return obj[key]


def _mapping(value: object, what: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise _Malformed(f"{what} is not an object")
    return cast(Mapping[str, object], value)


def _list(value: object, what: str) -> list[object]:
    if not isinstance(value, list):
        raise _Malformed(f"{what} is not a list")
    return cast(list[object], value)


def _string(value: object, what: str) -> str:
    if not isinstance(value, str):
        raise _Malformed(f"{what} is not a string")
    return value


def _optional_string(value: object, what: str) -> str | None:
    return None if value is None else _string(value, what)


def _integer(value: object, what: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise _Malformed(f"{what} is not an integer")
    return value


def _optional_integer(value: object, what: str) -> int | None:
    return None if value is None else _integer(value, what)


def _boolean(value: object, what: str) -> bool:
    if not isinstance(value, bool):
        raise _Malformed(f"{what} is not a boolean")
    return value


def _decimal(value: object, what: str) -> Decimal:
    text = _string(value, what)
    try:
        parsed = Decimal(text)
    except InvalidOperation:
        raise _Malformed(f"{what} is not a decimal") from None
    if not parsed.is_finite():
        raise _Malformed(f"{what} is not finite")
    return parsed


def _optional_decimal(value: object, what: str) -> Decimal | None:
    return None if value is None else _decimal(value, what)


def _one_of(value: object, allowed: frozenset[str], what: str) -> str:
    text = _string(value, what)
    if text not in allowed:
        raise _Malformed(f"{what} {text!r} is not one of {sorted(allowed)}")
    return text


def _order_record(value: object) -> OrderRecord:
    obj = _mapping(value, "order")
    return OrderRecord(
        order_id=_string(_field(obj, "id"), "order id"),
        slot=_string(_field(obj, "slot"), "order slot"),
        side=_one_of(_field(obj, "side"), _SIDES, "order side"),
        order_type=_one_of(_field(obj, "type"), _ORDER_TYPES, "order type"),
        trigger_price=_optional_decimal(_field(obj, "trigger_price"), "trigger price"),
        quantity=_decimal(_field(obj, "quantity"), "order quantity"),
        leaves=_decimal(_field(obj, "leaves"), "order leaves"),
        state=cast(OrderState, _one_of(_field(obj, "state"), _ORDER_STATES, "order state")),
        cancel_requested=_boolean(_field(obj, "cancel_requested"), "cancel_requested"),
    )


def _replacement_record(value: object) -> ReplacementRecord:
    obj = _mapping(value, "replacement")
    queued_raw = _field(obj, "queued")
    queued_price: Decimal | None = None
    queued_reason: str | None = None
    if queued_raw is not None:
        queued = _mapping(queued_raw, "queued request")
        queued_price = _decimal(_field(queued, "price"), "queued price")
        queued_reason = _optional_string(_field(queued, "loosen_reason"), "loosen reason")
    return ReplacementRecord(
        slot=_string(_field(obj, "slot"), "replacement slot"),
        incoming=_string(_field(obj, "incoming"), "incoming id"),
        price=_decimal(_field(obj, "price"), "replacement price"),
        retiring=tuple(
            _string(item, "retiring id") for item in _list(_field(obj, "retiring"), "retiring")
        ),
        accepted=_boolean(_field(obj, "accepted"), "accepted"),
        abandoned=_boolean(_field(obj, "abandoned"), "abandoned"),
        started_ns=_integer(_field(obj, "started_ns"), "started_ns"),
        queued_price=queued_price,
        queued_loosen_reason=queued_reason,
    )


def _slot_record(value: object) -> SlotRecord:
    obj = _mapping(value, "slot")
    return SlotRecord(
        name=_string(_field(obj, "name"), "slot name"),
        kind=_one_of(_field(obj, "kind"), _SLOT_KINDS, "slot kind"),
        quantity=_decimal(_field(obj, "quantity"), "slot quantity"),
        entry_quantity=_decimal(_field(obj, "entry_quantity"), "entry quantity"),
        entry_average=_decimal(_field(obj, "entry_average"), "entry average"),
        fallback_average=_decimal(_field(obj, "fallback_average"), "fallback average"),
        carried_bound=_optional_decimal(_field(obj, "carried_bound"), "carried bound"),
        carried_quantity=_decimal(_field(obj, "carried_quantity"), "carried quantity"),
        stop_price=_optional_decimal(_field(obj, "stop_price"), "stop price"),
        cost_source=_one_of(_field(obj, "cost_source"), _COST_SOURCES, "cost source"),
    )


def _section_record(instrument_id: str, value: object) -> SectionRecord:
    obj = _mapping(value, f"section {instrument_id}")
    state = cast(SectionState, _one_of(_field(obj, "state"), _SECTION_STATES, "state"))
    quarantine_raw = _field(obj, "quarantine")
    reason: str | None = None
    since: str | None = None
    if state == "quarantined":
        quarantine = _mapping(quarantine_raw, "quarantine")
        reason = _string(_field(quarantine, "reason"), "quarantine reason")
        since = _string(_field(quarantine, "since"), "quarantine time")
    elif quarantine_raw is not None:
        raise _Malformed("a section that is not quarantined carries a quarantine")
    position_raw = _field(obj, "position")
    position: PositionRecord | None = None
    if position_raw is not None:
        p = _mapping(position_raw, "position")
        position = PositionRecord(
            side=_one_of(_field(p, "side"), _POSITION_SIDES, "position side"),
            quantity=_decimal(_field(p, "quantity"), "position quantity"),
            average=_optional_decimal(_field(p, "average"), "position average"),
            tick=_optional_decimal(_field(p, "tick"), "tick"),
        )
    return SectionRecord(
        instrument_id=instrument_id,
        state=state,
        position=position,
        cycle=_optional_integer(_field(obj, "cycle"), "cycle"),
        next_sequence=_integer(_field(obj, "next_sequence"), "next_sequence"),
        last_cycle=_integer(_field(obj, "last_cycle"), "last_cycle"),
        slots=tuple(_slot_record(v) for v in _list(_field(obj, "slots"), "slots")),
        orders=tuple(_order_record(v) for v in _list(_field(obj, "orders"), "orders")),
        replacements=tuple(
            _replacement_record(v) for v in _list(_field(obj, "replacements"), "replacements")
        ),
        intents=tuple(_order_record(v) for v in _list(_field(obj, "intents"), "intents")),
        guards=tuple(_order_record(v) for v in _list(_field(obj, "guards"), "guards")),
        quarantine_reason=reason,
        quarantined_at=since,
    )


def decode_checkpoint(data: bytes, *, strategy_id: str, owner: str) -> Checkpoint:
    """Read a checkpoint written for ``strategy_id`` with owner digest ``owner``.

    Raises ``CheckpointUnreadable``: ``version`` for a format this toolkit does not
    know, ``strategy`` or ``owner`` for another strategy's file, ``unreadable`` for
    anything else that is not a whole checkpoint.
    """
    try:
        document = _mapping(json.loads(data.decode("utf-8")), "checkpoint")
    except (UnicodeDecodeError, json.JSONDecodeError, _Malformed) as exc:
        raise CheckpointUnreadable("unreadable", str(exc)) from None
    version = document.get("format")
    if not isinstance(version, int) or isinstance(version, bool):
        raise CheckpointUnreadable("unreadable", "no format version")
    if version != FORMAT_VERSION:
        raise CheckpointUnreadable(
            "version", f"format {version}, this toolkit reads {FORMAT_VERSION}"
        )
    if document.get("strategy_id") != strategy_id:
        raise CheckpointUnreadable(
            "strategy", f"written for {document.get('strategy_id')!r}, not {strategy_id!r}"
        )
    if document.get("owner") != owner:
        raise CheckpointUnreadable(
            "owner", f"owner digest {document.get('owner')!r}, not {owner!r}"
        )
    try:
        instruments = _mapping(_field(document, "instruments"), "instruments")
        return Checkpoint(
            strategy_id=strategy_id,
            owner=owner,
            cycle_floor=_integer(_field(document, "cycle_floor"), "cycle_floor"),
            sections=tuple(
                _section_record(instrument_id, value)
                for instrument_id, value in sorted(instruments.items())
            ),
            write_sequence=_integer(_field(document, "write_sequence"), "write_sequence"),
            written_at=_string(_field(document, "written_at"), "written_at"),
        )
    except (_Malformed, ValueError) as exc:
        raise CheckpointUnreadable("unreadable", str(exc)) from None


# ---- the directory and its files ----------------------------------------------------


def _owner_ok(st_uid: int, uid: int) -> bool:
    return st_uid in (0, uid)


def _absolute(path: str | os.PathLike[str]) -> Path:
    directory = Path(path)
    if not directory.is_absolute() or ".." in directory.parts:
        raise CheckpointDirectoryError(directory, "not an absolute path")
    return directory


def check_directory(path: str | os.PathLike[str], *, uid: int | None = None) -> Path:
    """Return ``path`` if it may hold the checkpoint, else raise ``CheckpointDirectoryError``:
    its subclass ``CheckpointDirectoryUnreadable`` where that could not be found out.

    ``uid`` is the user the files must belong to; this process's by default.

    Every level that can be looked at is judged, also above one that cannot: a path below a
    link to nothing is not there, and will not be while the link is.
    """
    owner = os.geteuid() if uid is None else uid
    directory = _absolute(path)
    not_shown: CheckpointDirectoryError | None = None
    for level in (directory, *directory.parents):
        try:
            value = level.lstat()
        except OSError as exc:
            error = _not_shown(level, "read", exc)
            if not isinstance(error, CheckpointDirectoryUnreadable):
                raise error from None
            not_shown = not_shown or error
            continue
        whose = "" if level is directory else "a parent is "
        if not stat.S_ISDIR(value.st_mode):
            raise CheckpointDirectoryError(level, f"{whose}not a directory")
        if not _owner_ok(value.st_uid, owner):
            raise CheckpointDirectoryError(level, f"{whose}owned by another user")
        sticky_root = value.st_uid == 0 and value.st_mode & stat.S_ISVTX
        if value.st_mode & 0o022 and (level is directory or not sticky_root):
            raise CheckpointDirectoryError(level, f"{whose}writable by group or others")
    if not_shown is not None:
        raise not_shown
    for name in (CHECKPOINT_NAME, LOCK_NAME):
        existing = directory / name
        try:
            fd = os.open(existing, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _not_shown(existing, "opened", exc) from None
        try:
            _check_open_file(fd, existing, owner)
        finally:
            os.close(fd)
    return directory


def _check_open_file(fd: int, path: Path, uid: int) -> None:
    value = os.fstat(fd)
    if not stat.S_ISREG(value.st_mode):
        raise CheckpointDirectoryError(path, "not a regular file")
    if value.st_uid != uid:
        raise CheckpointDirectoryError(path, "owned by another user")
    if value.st_mode & 0o022:
        raise CheckpointDirectoryError(path, "writable by group or others")


_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class CheckpointDirectory:
    """The checkpoint directory, held open. Its lock and files are reached through
    this descriptor only, so they stay in the directory that was checked when it was
    opened, whatever its path names afterwards."""

    def __init__(self, fd: int, path: Path) -> None:
        self._fd: int | None = fd
        self.path = path

    @classmethod
    def open(cls, path: str | os.PathLike[str], *, uid: int | None = None) -> CheckpointDirectory:
        """Open ``path`` and check it as ``check_directory`` does. Refused, too, if
        once opened the path no longer names the directory that was opened."""
        owner = os.geteuid() if uid is None else uid
        directory = _absolute(path)
        try:
            fd = os.open(directory, _DIRECTORY_FLAGS)
        except OSError as exc:
            check_directory(directory, uid=owner)
            raise _not_shown(directory, "opened", exc) from None
        try:
            check_directory(directory, uid=owner)
            opened = os.fstat(fd)
            try:
                named = os.lstat(directory)
            except OSError as exc:
                raise _not_shown(directory, "read", exc) from None
            # The directory checked is the one held open.
            if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
                raise CheckpointDirectoryError(directory, "replaced while it was opened")
        except BaseException:
            os.close(fd)
            raise
        return cls(fd, directory)

    @property
    def fd(self) -> int:
        if self._fd is None:
            raise CheckpointError(f"the checkpoint directory {self.path} is closed")
        return self._fd

    def close(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        os.close(fd)


@contextmanager
def _descriptor(directory: CheckpointDirectory | Path) -> Iterator[int]:
    """The descriptor ``directory`` is reached through: its own when it is held open,
    else one opened for this call (without checking the directory)."""
    if isinstance(directory, CheckpointDirectory):
        yield directory.fd
        return
    fd = os.open(directory, _DIRECTORY_FLAGS)
    try:
        yield fd
    finally:
        os.close(fd)


def _path_of(directory: CheckpointDirectory | Path) -> Path:
    return directory.path if isinstance(directory, CheckpointDirectory) else directory


def read_checkpoint_file(
    directory: CheckpointDirectory | Path, *, uid: int | None = None, name: str = CHECKPOINT_NAME
) -> bytes | None:
    """The checkpoint's bytes, None when there is no file. Raises
    ``CheckpointDirectoryError`` for a file that fails the checks."""
    owner = os.geteuid() if uid is None else uid
    path = _path_of(directory) / name
    with _descriptor(directory) as directory_fd:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise _not_shown(path, "opened", exc) from None
    try:
        _check_open_file(fd, path, owner)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def write_checkpoint_file(
    directory: CheckpointDirectory | Path, data: bytes, *, name: str = CHECKPOINT_NAME
) -> None:
    """Replace the checkpoint with ``data`` atomically.

    Raises ``OSError`` on failure. Up to the rename, the old file is untouched. If
    the rename went through and the directory could not be synced afterwards,
    ``CheckpointNotDurable`` is raised: the file already reads as ``data``.
    """
    with _descriptor(directory) as directory_fd:
        temporary = f".{Path(name).stem}.{secrets.token_hex(8)}{_TEMPORARY_SUFFIX}"
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_fd,
        )
        try:
            try:
                view = memoryview(data)
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        except BaseException:
            try:
                os.unlink(temporary, dir_fd=directory_fd)
            except OSError:
                pass
            raise
        try:
            os.fsync(directory_fd)
        except OSError as exc:
            raise CheckpointNotDurable(
                exc.errno, f"the directory could not be synced: {exc.strerror}"
            ) from exc


Writer = Callable[[CheckpointDirectory, bytes], None]


class CheckpointLock:
    """The directory's single-writer lock: an exclusive lock on a file in it, held for
    as long as this object holds it."""

    def __init__(self, fd: int, path: Path) -> None:
        self._fd: int | None = fd
        self.path = path

    @classmethod
    def acquire(
        cls,
        directory: CheckpointDirectory | Path,
        *,
        uid: int | None = None,
        name: str = LOCK_NAME,
    ) -> CheckpointLock:
        owner = os.geteuid() if uid is None else uid
        path = _path_of(directory) / name
        with _descriptor(directory) as directory_fd:
            try:
                fd = os.open(
                    name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory_fd
                )
            except OSError as exc:
                raise _not_shown(path, "opened", exc) from None
        try:
            _check_open_file(fd, path, owner)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                    raise CheckpointLocked(
                        f"the checkpoint directory {path.parent} is held by another writer"
                    ) from None
                raise
        except BaseException:
            os.close(fd)
            raise
        return cls(fd, path)

    @property
    def held(self) -> bool:
        return self._fd is not None

    @property
    def marked(self) -> bool:
        """Whether an earlier holder left its mark in the lock file."""
        return self._fd is not None and os.fstat(self._fd).st_size > 0

    def mark(self) -> None:
        """Note in the lock file that the file it guards was written once, so that a later
        holder that does not find it knows it was lost."""
        if self._fd is None or self.marked:
            return
        os.write(self._fd, b"written\n")
        os.fsync(self._fd)

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
