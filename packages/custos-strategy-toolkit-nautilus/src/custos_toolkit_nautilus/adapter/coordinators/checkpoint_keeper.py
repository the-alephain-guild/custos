"""Keeps the durable checkpoint of the strategy's slot stops in step with them.

The checkpoint (``adapter.protective_checkpoint``) is committed once per engine event,
at its outermost boundary: every order and position event, every bar's hygiene and
decision, every slot-stop timer, a strategy's ``protect()`` and the start-up recovery
enter a boundary, and only leaving the outermost one writes. Events delivered while
another is being handled (a refusal sent back from inside ``submit_order``, a request
queued behind a replacement) are committed with it.

A bar is two events: its hygiene (the stale-order sweep, the protection repairs, the
slot upkeep) is committed first, then its decision. Each is whole on its own, so an
indicator that fails in the decision does not undo what the hygiene settled.

Within an event, what goes to the venue is written first. Before a slot order is sent
the file is rewritten as last committed plus every order decided since (``intents``)
and every cancel asked for since, with the numbering advanced; before a cancel of a
slot order is sent the same is done with the order marked as having a cancel requested
(and a timed-out replacement marked abandoned). What was written ahead stays in every
later write until a whole commit succeeds, even across events whose commits failed. So
a restart after a crash at any point knows every order that may be on the venue. A
replacing stop held back because its write failed is taken out again: it never went.

A write that fails pauses new risk for the whole strategy until a later commit writes
the whole state, durably; until then every event tries the commit again, even one that
changed nothing. Meanwhile each order is judged on its own. A replacing stop is not
sent (the slot's resting stops still protect it); every other stop and exit is sent,
since without it quantity would rest unprotected. No cancel of a slot order is sent,
not even one sent before and asked again: those orders only reduce, and they stay until
a write succeeds. Three closes of positions are the exception, and their cancels go out
regardless: the runner's flatten before a stop (it declared ``prepare_shutdown`` with
``flatten``, which holds until it gives that up or the strategy is reset), an operator's
``emergency_close``, and the cleanup after the venue reports the position closed. Each
ends with the position flat, where a stop protects nothing. The last two are leave for
the instrument being closed only (the cleanup: for the orders it cancels), so what the
strategy cancels elsewhere when it is called back meanwhile is held back as ever. A
write renamed into place whose directory could not be synced is a failed write for all
of this, yet the file reads as the new version, so what is written next builds on it.

One cancel is written once. The slots write ahead the cancels they decide and the
strategy's ``cancel_order`` lets each out on that write (``cancel_written``); a cancel
from anywhere else is written by ``cancel_order`` itself. Either way every attempt is
written anew: asking again is another cancel.

An event that fails with an exception after changing an instrument's slot state
quarantines that instrument: its section is written as it was last on disk, with the
numbering advanced, marked quarantined; memory changed half way is not written. What
the event changed is judged against the instruments' state when it began, not against
the last commit: a change a failed commit left unwritten is not this event's. If the
state at the beginning cannot be read, the event is handled all the same and, should it
fail, taken as having changed it. The section stays as written from then on, except for
what went to the venue and was or could not be written ahead, before or since: its
numbering, its cancel and abandonment marks, and the orders and replacements sent, which
are kept as ``intents`` and ``replacements``, and the guards placed for it since
(``coordinators.slot_quarantine``), kept as they now are. Its position goes from it once
the venue closed that position (``position_ended``): the stop price recorded beside it is
what a guard goes by, and holds for no other position. New risk is paused for it. An
instrument the event did not change is committed as usual. A slot order that neither the
cache nor what was written knows about is not made up: its instrument is quarantined.

A quarantined instrument's stops are left alone. ``refuses_order``,
``refuses_cancel`` and ``refuses_change`` are asked at the strategy's own calls to the
venue, whoever makes them, before anything is written ahead. No order is changed in place.
A cancel is refused for an order that only reduces; one that could add risk may always be
cancelled, for it could fill once nothing runs that would guard it. Three cancels pass:
what is left once the venue reports the position closed, an operator's ``emergency_close``
(both ``cancels_exempt``), and the runner's flatten before a stop (``flattening``). Two
orders pass, each known by its id however late whoever stands between the strategy and the
venue sends it on: a guard, and a close the strategy itself built for the whole position,
in whichever of its ways of closing one (``close_built``), as long as it can only close.

Being sent on late matters with nothing quarantined too. A close in its plain form, one
that is not reduce-only, is measured against the position whenever it arrives: the
position may be gone by then, and the close would open the other side. So is the close of an
exit signal, of all of the position or a part of it (``exit_built``): it goes as long as it
only closes. A quarantine gives it no leave, for it is what the strategy decided. In a list
no plain close goes: every order of it would be measured before any of them counts as
working, and together they could sell more than is held. A slot
order that is not one of its slots' any more is refused: another is in its place, or the
position is gone.

The flatten's leave ends with the shutdown: when the runner gives it up
(``shutdown_incomplete``), and with a strategy reset or started again. While it holds, no
slot of any instrument places anything. Given up after a start that never judged what it
found, it leaves every position still open quarantined for the rest of the run. Whenever an instrument is quarantined, what its
position lacks is covered before the event that did it is committed.

At a start nothing is committed before the recovery has judged what the file says
(``after_recovery``): the file is what the judgement goes by, and until then the slots in
memory are empty. Nor does anything of the strategy's own change what is at the venue
before that, with or without a directory (``hold_until_judged``): its start hook runs
first, and which instruments are quarantined is not known yet. A start that fails before
that leaves it so until a reset or the next start (``start_failed``): only the runner's
flatten and an operator's ``emergency_close`` take anything down then. What
NautilusTrader's own calls for closing a position send does not come by here at all; it
only reduces. An instrument judged by a run without a directory, or with a file that
cannot be read, is quarantined in memory only.

A strategy reset and started again starts from the file, as a new one would. A
quarantine the file does not know yet is the exception: the reset tries once more to
write it, and failing that it is kept, its instrument stays paused, and the next start
writes it. One held in memory only ends with the reset; the next start judges again.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

from nautilus_trader.common import LogColor
from nautilus_trader.model import ClientOrderId, InstrumentId, OrderType

from custos_toolkit_nautilus.adapter.protective_checkpoint import (
    Checkpoint,
    OrderState,
    CheckpointDirectory,
    CheckpointDirectoryError,
    CheckpointLock,
    CheckpointNotDurable,
    CheckpointUnreadable,
    OrderRecord,
    PositionRecord,
    ReplacementRecord,
    SectionRecord,
    SlotRecord,
    Writer,
    decode_checkpoint,
    encode_checkpoint,
    read_checkpoint_file,
    write_checkpoint_file,
)
from custos_toolkit_nautilus.adapter.protective_order_ids import owner_token, parse_slot_order_id
from custos_toolkit_nautilus.adapter.protective_slots import (
    ProtectiveSlot,
    Replacement,
    stop_side,
)
from custos_toolkit_nautilus.adapter.strategy_core import (
    BlockReason,
    order_only_reduces,
    read_cash_account,
)

if TYPE_CHECKING:
    from custos_toolkit_nautilus.adapter.pair_context import PairContext
    from custos_toolkit_nautilus.adapter.runtime_types import Order
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy


class _Written(Enum):
    """How far a write got."""

    DURABLE = "durable"
    # Renamed into place, the directory not synced: it reads as the new version, and
    # a crash may still bring back the old one.
    IN_PLACE = "in place"
    FAILED = "failed"


@dataclass(frozen=True)
class _Exemption:
    """A close in progress: whose cancels go out even when they cannot be written."""

    instrument: str
    # The orders the close cancels; None: every slot order of the instrument.
    orders: frozenset[str] | None = None

    def covers(self, instrument: str, order_ids: set[str]) -> bool:
        return instrument == self.instrument and (self.orders is None or order_ids <= self.orders)


@dataclass
class _Pending:
    """What one instrument's event wrote ahead so far."""

    intents: list[OrderRecord] = field(default_factory=list)
    guards: list[OrderRecord] = field(default_factory=list)
    replacements: list[ReplacementRecord] = field(default_factory=list)
    cancels: set[str] = field(default_factory=set)
    abandoned: set[str] = field(default_factory=set)
    cycle: int | None = None
    next_sequence: int = 0
    last_cycle: int = -1


class _UnknownOrder(Exception):
    """A slot order known to neither the cache nor what was written for it."""


def _iso(ns: int) -> str:
    seconds, rest = divmod(ns, 1_000_000_000)
    moment = datetime.fromtimestamp(seconds, tz=UTC) + timedelta(microseconds=rest // 1_000)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _decimal(value: object) -> Decimal:
    return Decimal(str(value))


class CheckpointKeeper:
    """The strategy's checkpoint writer. Inactive (every check passes, nothing is
    written) until ``open`` has taken the directory's lock."""

    def __init__(self, strategy: NautilusTradingStrategy) -> None:
        self._strategy = strategy
        self.writer: Writer = write_checkpoint_file
        self._clear()

    def _clear(self) -> None:
        self._directory: CheckpointDirectory | None = None
        self._lock: CheckpointLock | None = None
        # False while the file found at start could not be read: nothing is written
        # this run, and the file stays as it was found.
        self._writable = False
        self._loaded: Checkpoint | None = None
        self._baseline: Checkpoint | None = None
        self._on_disk: Checkpoint | None = None
        # The last version this run wrote that is known to outlast a crash (not one whose
        # directory could not be synced).
        self._durable: Checkpoint | None = None
        self._frozen: dict[str, SectionRecord] = {}
        # Of those, the ones no file is to know of: judged without a directory, or with a
        # file that cannot be read.
        self._memory_only: set[str] = set()
        # Instruments whose position closed since the last commit: what the file has of it is
        # about no position any more.
        self._ended: set[str] = set()
        # Quarantined since the last look at what their positions lack.
        self._to_guard: set[str] = set()
        # Quarantined instruments whose position the venue closed: released once nothing
        # of theirs rests.
        self._closing: set[str] = set()
        # False from the start until the recovery has judged the file: no commit yet.
        self._recovered = False
        self._facts: dict[str, OrderRecord] = {}
        self._cancelled: set[str] = set()
        # What was written ahead and is not yet in a whole commit, by instrument.
        self._pending: dict[str, _Pending] = {}
        # Each instrument's slot state as the outermost event found it (None: unknown).
        self._entered: dict[str, SectionRecord | None] = {}
        self._depth = 0
        self._failed = False
        self._write_failed = False
        self._force_commit = False
        self._write_sequence = 0
        # The closes of positions in progress (cancels_exempt), innermost last.
        self._exempt: list[_Exemption] = []
        # Cancels written ahead and about to pass through cancel_order (cancel_written).
        self._written_cancels: set[str] = set()
        # The closing orders the strategy built itself (close_built), each with the
        # instrument whose position it closes; none ("") once it was refused.
        self._closes: dict[str, str] = {}
        # Of those, the ones an exit signal asked for (exit_built).
        self._exits: set[str] = set()
        # Whether a start has not judged what it finds yet, and whether it failed before it
        # had and never will.
        self._unjudged = False
        self._start_failed = False

    # ---- lifecycle ------------------------------------------------------------------

    @property
    def active(self) -> bool:
        return self._lock is not None

    @property
    def loaded(self) -> Checkpoint | None:
        """The checkpoint read at start, if there was a readable one."""
        return self._loaded

    @property
    def readable(self) -> bool:
        """Whether the file found at start could be used (or there was none)."""
        return self._writable

    def open(self, path: Path) -> None:
        """Check the directory again, hold it open, take its lock and read what it
        holds. Raises if the lock is held elsewhere or the directory fails its checks;
        a file that cannot be read pauses new risk, is left as found, and nothing is
        written this run.

        Whatever an earlier start of the same strategy left (one that failed, one reset
        without its base reset running) is dropped first, as ``reset`` drops it."""
        self.reset()
        directory = CheckpointDirectory.open(path)
        try:
            self._lock = CheckpointLock.acquire(directory)
        except BaseException:
            directory.close()
            raise
        self._directory = directory
        try:
            self._read(directory)
        except BaseException:
            self.close()
            raise

    def _read(self, directory: CheckpointDirectory) -> None:
        s = self._strategy
        strategy_id = str(s.strategy_id)
        try:
            data = read_checkpoint_file(directory)
            loaded = (
                None
                if data is None
                else decode_checkpoint(
                    data, strategy_id=strategy_id, owner=owner_token(strategy_id)
                )
            )
        except (CheckpointUnreadable, CheckpointDirectoryError) as exc:
            self._writable = False
            s.pause(BlockReason.PERSISTENCE_UNAVAILABLE, None, str(exc))
            s.log.error(
                f"The slot checkpoint in {directory.path} cannot be used ({exc}); it is left as "
                "it is, nothing is written this run and new risk is paused. Move the file "
                "away and restart to start again from the venue's state",
                color=LogColor.RED,
            )
            return
        self._writable = True
        self._loaded = loaded
        self._baseline = loaded
        self._on_disk = loaded
        if loaded is not None:
            self._write_sequence = loaded.write_sequence

    def close(self) -> None:
        """Release the directory's lock and let go of the directory."""
        if self._lock is not None:
            self._lock.release()
            self._lock = None
        if self._directory is not None:
            self._directory.close()
            self._directory = None

    def reset(self) -> None:
        """Back to how a new strategy finds it: the directory let go, nothing kept of
        the run, and the pauses this keeper set lifted. A start afterwards reads them
        back from the file, as a new strategy would.

        A quarantine not yet safely in the file is tried once more. Only what was last
        committed and written ahead goes with it: by now the engine may have dropped the
        orders and instruments the slots would be read against. If it still cannot be
        written it is kept with its pause, for the next start to write."""
        s = self._strategy
        kept = self._unsaved_quarantines()
        if kept and self._write_ahead():
            kept = {}
        self.close()
        s.lift_block(BlockReason.PERSISTENCE_UNAVAILABLE)
        for ctx in s._contexts.values():
            if str(ctx.instrument_id) not in kept:
                s.lift_block(BlockReason.QUARANTINED, ctx.instrument_id)
        self._clear()
        self._frozen = kept
        for key, section in kept.items():
            s.log.error(
                f"[{key}] Its slot stops stay quarantined over the reset "
                f"({section.quarantine_reason}): the checkpoint could not be written, so "
                "the file does not say so; new risk stays paused for it",
                color=LogColor.RED,
            )

    def _unsaved_quarantines(self) -> dict[str, SectionRecord]:
        """The quarantined sections the file is not known to hold as they are now."""
        unsaved: dict[str, SectionRecord] = {}
        for key in list(self._frozen):
            if key in self._memory_only:
                continue
            section = self._frozen_section(key)
            if self._durable is None or self._durable.section(key) != section:
                unsaved[key] = section
        return unsaved

    @contextmanager
    def cancels_exempt(
        self, instrument_id: InstrumentId, order_ids: Iterable[ClientOrderId] | None = None
    ) -> Iterator[None]:
        """Cancels of ``instrument_id``'s slot orders (only ``order_ids``, if given) sent
        inside go out even when they cannot be written ahead: they are part of closing
        its position (an operator's emergency close, the cleanup after the venue reports
        the position closed), where a resting stop has nothing left to protect and would
        only get in the close's way. A cancel of anything else sent meanwhile, by code
        called back from inside, is held to its write as ever. A cancel that is not
        written is logged; the mark goes into the next write that succeeds."""
        orders = None if order_ids is None else frozenset(str(o) for o in order_ids)
        self._exempt.append(_Exemption(str(instrument_id), orders))
        try:
            yield
        finally:
            self._exempt.pop()

    @property
    def flattening(self) -> bool:
        """Whether the runner is closing every position before a stop. It cancels by id,
        each order on its own, and closes once none rests; what it declared with
        ``prepare_shutdown`` is what tells its calls apart. Its giving up
        (``shutdown_incomplete``), a reset or a new start ends it."""
        return self._strategy._shutdown_position_policy == "flatten"

    def _cancels_exempt(self, ctx: PairContext, order_ids: set[str]) -> bool:
        if self.flattening:
            return True
        key = str(ctx.instrument_id)
        return any(exemption.covers(key, order_ids) for exemption in self._exempt)

    @contextmanager
    def cancel_written(self, order_id: ClientOrderId) -> Iterator[None]:
        """``note_cancel`` just let a cancel of ``order_id`` go: the one sent inside
        through the strategy's ``cancel_order`` is that one, and is not written again."""
        key = str(order_id)
        self._written_cancels.add(key)
        try:
            yield
        finally:
            self._written_cancels.discard(key)

    def take_written_cancel(self, order_id: ClientOrderId) -> bool:
        """Whether this cancel of ``order_id`` is the one written just now; it is taken
        for one cancel only."""
        key = str(order_id)
        if key not in self._written_cancels:
            return False
        self._written_cancels.discard(key)
        return True

    # ---- the start ------------------------------------------------------------------

    def hold_until_judged(self) -> None:
        """The start will judge the slot stops it finds. Until it has (``start_judged``),
        nothing of the strategy's own changes what is at the venue, whatever its start hook
        asks for: which instrument is quarantined is not known yet. Only the slots' own
        orders and cancels, which the recovery decides, go out."""
        self._unjudged = True

    def start_judged(self) -> None:
        """The start's recovery is over: the strategy's calls are judged by what is
        quarantined from here on."""
        self._unjudged = False

    def start_failed(self) -> None:
        """The start failed. If it had not judged what it found, it never will: what is held
        back stays held back until a reset or the next start. Whoever closes the position
        meanwhile still can: the cancels of the runner's flatten and of an operator's
        ``emergency_close``, and the closes built for them, go out."""
        self._start_failed = self._unjudged

    @property
    def never_judged(self) -> bool:
        """Whether the start failed before it had judged what it found: the slots say nothing
        of the positions there."""
        return self._start_failed

    def _start_keeps(self, instrument_id: InstrumentId) -> bool:
        """Whether what rests for ``instrument_id`` stays because no start has judged it."""
        return self._unjudged and not (self._start_failed and self._being_closed(instrument_id))

    def _refused_in_start(self, what: str) -> bool:
        why = "its start failed" if self._start_failed else "the strategy is starting"
        self._strategy.log.error(
            f"{what} is not sent: {why}, and nothing is changed at the venue before the slot "
            "stops found are judged",
            color=LogColor.RED,
        )
        return True

    def restore_numbering(self) -> None:
        """Number every slot order above what the checkpoint read at start (and a
        quarantine kept over a reset) has seen, so an id used before the restart, open
        or finished, never comes back."""
        loaded = self._loaded
        sections = (*(loaded.sections if loaded is not None else ()), *self._frozen.values())
        if not sections:
            return
        coordinator = self._strategy._protective_stops
        floor = loaded.cycle_floor if loaded is not None else -1
        for section in sections:
            floor = max(floor, section.last_cycle)
            if section.cycle is not None:
                floor = max(floor, section.cycle)
            for record in (*section.orders, *section.intents, *section.guards):
                parsed = parse_slot_order_id(record.order_id)
                if parsed is not None:
                    floor = max(floor, parsed.cycle)
        coordinator.raise_cycle_floor(floor)
        contexts = {str(ctx.instrument_id): ctx for ctx in self._strategy._contexts.values()}
        for found in sections:
            ctx = contexts.get(found.instrument_id)
            if ctx is None:
                continue
            sequence = found.next_sequence
            for record in (*found.orders, *found.intents, *found.guards):
                parsed = parse_slot_order_id(record.order_id)
                if parsed is not None and parsed.cycle == found.cycle:
                    sequence = max(sequence, parsed.sequence + 1)
            ctx.protective_slots.raise_numbering(
                last_cycle=found.last_cycle
                if found.cycle is None
                else max(found.last_cycle, found.cycle),
                cycle=found.cycle,
                next_sequence=sequence,
            )

    def section_at_start(self, ctx: PairContext) -> SectionRecord | None:
        """What is known of ``ctx``'s instrument from before this start: what a reset
        kept, else what the file says."""
        key = str(ctx.instrument_id)
        kept = self._frozen.get(key)
        if kept is not None:
            return kept
        return self._loaded.section(key) if self._loaded is not None else None

    def kept_over_reset(self, ctx: PairContext) -> bool:
        """Whether a quarantine of ``ctx``'s is held from before a reset."""
        return str(ctx.instrument_id) in self._frozen

    def unconfigured_sections(self) -> tuple[SectionRecord, ...]:
        """The file's sections of instruments this strategy does not trade."""
        if self._loaded is None:
            return ()
        configured = {str(ctx.instrument_id) for ctx in self._strategy._contexts.values()}
        return tuple(s for s in self._loaded.sections if s.instrument_id not in configured)

    def adopt_cancels(self, order_ids: Iterable[str]) -> None:
        """Cancels the checkpoint says were asked for, of orders taken back from it."""
        self._cancelled |= set(order_ids)

    def after_recovery(self) -> None:
        """The recovery has judged what was found at start: from here on events commit,
        and the start's checkpoint is written when this boundary closes."""
        self._recovered = True
        self._force_commit = True

    # ---- event boundaries -----------------------------------------------------------

    @contextmanager
    def event(self) -> Iterator[None]:
        """One event's boundary; the outermost one commits. An exception passing
        through any of them marks the event as failed half way."""
        if self._depth == 0:
            self._entered = self._state_now()
        self._depth += 1
        try:
            yield
        except BaseException:
            self._failed = True
            raise
        finally:
            self._depth -= 1
            if self._depth == 0:
                failed, self._failed = self._failed, False
                entered, self._entered = self._entered, {}
                try:
                    self._close_event(failed, entered)
                except Exception as exc:  # noqa: BLE001 — a commit must never stop the engine
                    self._note_write_failure(f"{type(exc).__name__}: {exc}")

    @contextmanager
    def judged(self, what: str) -> Iterator[None]:
        """Strategy code run inside an event, whose failure the caller logs and goes on
        from: if it raises after changing an instrument's slot state, that instrument
        is quarantined as if the event had failed. So it is if an event inside failed
        and the code went on. That failure is judged here, against what the code found,
        and is not the surrounding event's; one from before the code ran still is."""
        before = self._state_now()
        failed_before, self._failed = self._failed, False
        try:
            yield
        except BaseException:
            self._failed = True
            raise
        finally:
            failed, self._failed = self._failed, failed_before
            if failed:
                self._quarantine_changed(before, f"{what} failed after changing its slot state")

    def _close_event(self, failed: bool, entered: dict[str, SectionRecord | None]) -> None:
        if failed:
            self._quarantine_changed(entered, "an event failed after changing its slot state")
        while self._recovered or not self.active:
            self._quarantine_unknown()
            if not self._to_guard:
                break
            self._guard_within_event(entered)
        if not self.active:
            return
        if not self._writable:
            # Nothing is written this run; what was written ahead has nowhere to go.
            self._pending.clear()
            return
        if self._recovered:
            self._commit()

    def _quarantine_unknown(self) -> None:
        """Quarantine every instrument that has a slot order nobody knows, before the event is
        committed: what its position lacks is still covered within it."""
        if not self.active or not self._writable:
            return
        s = self._strategy
        for ctx in s._contexts.values():
            if str(ctx.instrument_id) in self._frozen:
                continue
            try:
                self._build(ctx)
            except _UnknownOrder as exc:
                s.log.error(f"[{ctx.pair}] {exc}; nothing is made up for it", color=LogColor.RED)
                self.quarantine(ctx, str(exc))
            except Exception:  # noqa: BLE001, S112 — the commit meets it again and says so
                continue

    def _guard_within_event(self, entered: dict[str, SectionRecord | None]) -> None:
        """Guard what this event quarantined before it is committed: an answer sent back
        at once is still part of it."""
        self._depth += 1
        try:
            self.guard_quarantined()
        finally:
            self._depth -= 1
        failed, self._failed = self._failed, False
        if failed:
            self._quarantine_changed(entered, "an event failed after changing its slot state")

    def _state_now(self) -> dict[str, SectionRecord | None]:
        """Each instrument's slot state as it would be written now, without what is read
        from the cache when written; None where it cannot be built, which compares as
        changed. Never raises: an event is handled whether or not its state is known."""
        if not self.active or not self._writable:
            return {}
        found: dict[str, SectionRecord | None] = {}
        for ctx in self._strategy._contexts.values():
            key = str(ctx.instrument_id)
            if key in self._frozen:
                continue
            try:
                found[key] = self._build(ctx).without_snapshots()
            except _UnknownOrder:
                found[key] = None
            except Exception as exc:  # noqa: BLE001 — the event must be handled regardless
                self._strategy.log.error(
                    f"[{ctx.pair}] The slot state could not be read for the checkpoint "
                    f"({type(exc).__name__}: {exc}); an event that fails is taken as having "
                    "changed it",
                    color=LogColor.RED,
                )
                found[key] = None
        return found

    def _quarantine_changed(self, before: dict[str, SectionRecord | None], reason: str) -> None:
        """Quarantine every instrument whose slot state is not what ``before`` found."""
        if not self.active or not self._writable:
            return
        now = self._state_now()
        for ctx in self._strategy._contexts.values():
            key = str(ctx.instrument_id)
            if key not in now:
                continue
            found = before.get(key)
            if found is None or now[key] is None or now[key] != found:
                self.quarantine(ctx, reason)

    # ---- writing ahead --------------------------------------------------------------

    def note_send(
        self,
        ctx: PairContext,
        order_id: ClientOrderId,
        *,
        slot: str,
        side: str,
        order_type: str,
        trigger_price: Decimal | None,
        quantity: Decimal,
        replacement: Replacement | None,
        guard: bool = False,
    ) -> bool:
        """Write ahead an order about to be sent (``guard``: one for a quarantined
        position). Returns whether it was written (always True without a checkpoint)."""
        if not self.active:
            return True
        record = OrderRecord(
            order_id=str(order_id),
            slot=slot,
            side=side,
            order_type=order_type,
            trigger_price=trigger_price,
            quantity=quantity,
            leaves=quantity,
        )
        self._facts[record.order_id] = record
        pending = self._pending_for(ctx)
        (pending.guards if guard else pending.intents).append(record)
        if replacement is not None:
            pending.replacements.append(self._replacement_record(slot, replacement))
        self._advance(ctx, pending)
        return self._write_ahead()

    def withdraw_send(self, ctx: PairContext, order_id: ClientOrderId) -> None:
        """``order_id`` was noted to be sent and is certainly not sent: it, and the
        replacement it was for, are not written again. The numbering it took stays
        taken."""
        if not self.active:
            return
        key = str(order_id)
        self._facts.pop(key, None)
        pending = self._pending.get(str(ctx.instrument_id))
        if pending is None:
            return
        pending.intents = [r for r in pending.intents if r.order_id != key]
        pending.replacements = [r for r in pending.replacements if r.incoming != key]

    def note_cancel(
        self,
        ctx: PairContext,
        order_ids: Iterable[ClientOrderId],
        *,
        abandoning: ClientOrderId | None = None,
    ) -> bool:
        """Write ahead cancels about to be sent (and, for a timed-out replacement, that
        it is abandoned). Returns whether they may be sent.

        A cancel asked again is written again too: it goes out only while writes
        succeed, whatever an earlier write already said about it. Inside a close of
        positions (``cancels_exempt``) a cancel goes out even when it cannot be
        written. A cancel of a quarantined instrument's slot order is refused before
        anything is written, unless it is part of such a close."""
        ids = {str(order_id) for order_id in order_ids}
        if self._quarantine_keeps(ctx.instrument_id, ids):
            return False
        if not self.active:
            return True
        if not ids and abandoning is None:
            return True
        pending = self._pending_for(ctx)
        added = ids - pending.cancels
        pending.cancels |= ids
        abandon = None if abandoning is None else str(abandoning)
        newly_abandoned = abandon is not None and abandon not in pending.abandoned
        if abandon is not None:
            pending.abandoned.add(abandon)
        self._advance(ctx, pending)
        if not self._write_ahead():
            if not self._cancels_exempt(ctx, ids):
                pending.cancels -= added
                if newly_abandoned and abandon is not None:
                    pending.abandoned.discard(abandon)
                return False
            self._strategy.log.warning(
                f"[{ctx.pair}] Cancels of slot orders {sorted(ids)} could not be written to "
                "the checkpoint; they are sent all the same, as part of closing the position",
                color=LogColor.YELLOW,
            )
        self._cancelled |= ids
        return True

    def is_slot_order(self, ctx: PairContext, order_id: ClientOrderId) -> bool:
        """Whether a cancel of ``order_id`` must be written ahead."""
        if ctx.protective_slots.owner_of(order_id) is not None:
            return True
        if ctx.protective_slots.retired_from(order_id) is not None:
            return True
        parsed = parse_slot_order_id(str(order_id))
        return parsed is not None and parsed.owner == owner_token(str(self._strategy.strategy_id))

    def _pending_for(self, ctx: PairContext) -> _Pending:
        return self._pending.setdefault(str(ctx.instrument_id), _Pending())

    @staticmethod
    def _advance(ctx: PairContext, pending: _Pending) -> None:
        slots = ctx.protective_slots
        pending.cycle = slots.cycle
        pending.next_sequence = slots.next_sequence
        pending.last_cycle = slots.last_cycle

    def _write_ahead(self) -> bool:
        base = self._baseline or self._empty()
        sections = {section.instrument_id: section for section in base.sections}
        for key, frozen in self._frozen.items():
            sections[key] = frozen
        for key in self._ended & set(sections):
            sections[key] = replace(sections[key], position=None)
        for key, pending in self._pending.items():
            section = sections.get(key) or SectionRecord(instrument_id=key, state="flat")
            sections[key] = self._apply(section, pending, frozen=key in self._frozen)
        document = replace(
            base,
            cycle_floor=max(base.cycle_floor, self._strategy._protective_stops.cycle_floor),
            sections=tuple(sections[key] for key in sorted(sections)),
        )
        return self._write(document) is _Written.DURABLE

    @staticmethod
    def _apply(section: SectionRecord, pending: _Pending, *, frozen: bool) -> SectionRecord:
        """``section`` with what was written ahead on top. An order or replacement it has
        already is not added again: a quarantined section keeps what it was given."""
        orders = {r.order_id for r in (*section.orders, *section.guards, *section.intents)}
        incoming = {r.incoming for r in section.replacements}
        intents = (*section.intents, *(r for r in pending.intents if r.order_id not in orders))
        guards = (*section.guards, *(r for r in pending.guards if r.order_id not in orders))
        replacements = (
            *section.replacements,
            *(r for r in pending.replacements if r.incoming not in incoming),
        )

        def marked(records: Iterable[OrderRecord]) -> tuple[OrderRecord, ...]:
            return tuple(
                replace(r, cancel_requested=True) if r.order_id in pending.cancels else r
                for r in records
            )

        def abandoned(records: Iterable[ReplacementRecord]) -> tuple[ReplacementRecord, ...]:
            return tuple(
                replace(r, abandoned=True) if r.incoming in pending.abandoned else r
                for r in records
            )

        moved = pending.cycle if pending.cycle is not None and not frozen else section.cycle
        return replace(
            section,
            cycle=moved,
            next_sequence=max(section.next_sequence, pending.next_sequence),
            last_cycle=max(section.last_cycle, pending.last_cycle),
            orders=marked(section.orders),
            guards=marked(guards),
            intents=marked(intents),
            replacements=abandoned(replacements),
        )

    # ---- quarantine -----------------------------------------------------------------

    def quarantine(
        self,
        ctx: PairContext,
        reason: str,
        *,
        found: tuple[OrderRecord, ...] = (),
        recorded: SectionRecord | None = None,
    ) -> None:
        """Fail ``ctx``'s instrument closed in the checkpoint: its section as last on
        disk, numbering advanced, quarantined; new risk paused for it. Where there is no
        section to go by, ``found`` is recorded as its orders: the strategy's own that
        rest at the venue. Without a directory, or with a file that cannot be read, only
        this run knows of it: it goes by what the file has of it (``recorded``) and by
        ``found`` where a start failed after reading the file and before judging it."""
        s = self._strategy
        key = str(ctx.instrument_id)
        memory_only = not self.active or not self._writable
        source = self._on_disk if self._on_disk is not None else self._baseline
        section = source.section(key) if source is not None and not memory_only else None
        if section is None and recorded is not None:
            section = replace(recorded, orders=(*found, *recorded.orders))
        if section is None:
            section = SectionRecord(instrument_id=key, state="flat", orders=found)
        if key in self._ended:
            section = replace(section, position=None)
        slots = ctx.protective_slots
        self._frozen[key] = replace(
            section,
            state="quarantined",
            quarantine_reason=reason,
            quarantined_at=_iso(s.clock.timestamp_ns()),
            next_sequence=max(section.next_sequence, slots.next_sequence),
            last_cycle=max(section.last_cycle, slots.last_cycle),
        )
        if memory_only:
            self._memory_only.add(key)
        self._to_guard.add(key)
        s.pause(BlockReason.QUARANTINED, ctx.instrument_id, reason)
        s.log.error(
            f"[{ctx.pair}] Slot stops quarantined: {reason}. What rests at the venue is left "
            "as it is; new risk is paused until the position is handled by hand",
            color=LogColor.RED,
        )

    def hold(self, ctx: PairContext, section: SectionRecord) -> None:
        """Keep ``ctx``'s instrument quarantined as ``section`` from before the start."""
        s = self._strategy
        key = str(ctx.instrument_id)
        self._frozen[key] = section
        self._to_guard.add(key)
        reason = section.quarantine_reason or ""
        s.pause(BlockReason.QUARANTINED, ctx.instrument_id, reason)
        s.log.error(
            f"[{ctx.pair}] Its slot stops were quarantined before the restart ({reason}); "
            "new risk stays paused until the position is handled by hand",
            color=LogColor.RED,
        )

    def position_ended(self, ctx: PairContext) -> None:
        """The venue closed the position ``ctx``'s instrument had until now. What is on
        record says nothing about the next one, whichever side it is on: a quarantined
        section keeps everything but the position, any other is written anew with the next
        commit."""
        key = str(ctx.instrument_id)
        frozen = self._frozen.get(key)
        if frozen is None:
            self._ended.add(key)
        else:
            self._frozen[key] = replace(frozen, position=None)

    def release(self, ctx: PairContext, why: str) -> None:
        """End ``ctx``'s quarantine: its position is gone and nothing of it rests."""
        s = self._strategy
        key = str(ctx.instrument_id)
        self._frozen.pop(key, None)
        self._ended.add(key)
        self._memory_only.discard(key)
        self._to_guard.discard(key)
        self._closing.discard(key)
        self._pending.pop(key, None)
        s.lift_block(BlockReason.QUARANTINED, ctx.instrument_id)
        s.log.warning(f"[{ctx.pair}] The quarantine is lifted: {why}", color=LogColor.YELLOW)

    def guard_quarantined(self) -> None:
        """Cover what the positions of the instruments quarantined since the last call
        lack. Never raises: every bar looks again."""
        s = self._strategy
        wanted, self._to_guard = self._to_guard, set()
        for ctx in list(s._contexts.values()):
            if str(ctx.instrument_id) not in wanted:
                continue
            try:
                s._protective_stops.quarantine.guard(ctx)
            except Exception as exc:  # noqa: BLE001 — the event must still commit
                s.log.error(
                    f"[{ctx.pair}] What the quarantined position lacks could not be covered "
                    f"({type(exc).__name__}: {exc}); the next bar tries again",
                    color=LogColor.RED,
                )

    def is_quarantined(self, ctx: PairContext) -> bool:
        return str(ctx.instrument_id) in self._frozen

    def quarantined_section(self, ctx: PairContext) -> SectionRecord:
        """What is on record of a quarantined instrument, what was written ahead since
        included."""
        return self._frozen_section(str(ctx.instrument_id))

    def begin_release(self, ctx: PairContext) -> None:
        """The venue closed the quarantined position: the quarantine ends once nothing of
        it rests."""
        self._closing.add(str(ctx.instrument_id))

    def end_release(self, ctx: PairContext) -> None:
        """A position is open again before the last one's orders were gone."""
        self._closing.discard(str(ctx.instrument_id))

    def releasing(self, ctx: PairContext) -> bool:
        return str(ctx.instrument_id) in self._closing

    def _being_closed(self, instrument_id: InstrumentId) -> bool:
        """Whether a close of ``instrument_id``'s whole position is under way: the runner's
        flatten before a stop, or an emergency close."""
        key = str(instrument_id)
        return self.flattening or any(
            e.instrument == key and e.orders is None for e in self._exempt
        )

    def cancels_everything(self, instrument_id: InstrumentId) -> bool:
        """Whether a cancel of all of ``instrument_id``'s orders may go out as one: the
        start has judged what it found, and it is not quarantined or its position is being
        closed."""
        return not self._unjudged and (
            str(instrument_id) not in self._frozen or self._being_closed(instrument_id)
        )

    def refuses_cancel(self, instrument_id: InstrumentId, order_ids: set[str]) -> bool:
        """Whether cancels of ``order_ids`` are refused at the strategy's own calls, and said
        to be: one of them only reduces, and either the start has not judged what it found
        and the slots did not decide the cancel, or a quarantine keeps it."""
        if self._start_keeps(instrument_id) and not order_ids <= self._written_cancels:
            kept = sorted(i for i in order_ids if self._only_reduces(instrument_id, i))
            if kept:
                return self._refused_in_start(f"[{instrument_id}] A cancel of {', '.join(kept)}")
        return self._quarantine_keeps(instrument_id, order_ids)

    def _quarantine_keeps(self, instrument_id: InstrumentId, order_ids: set[str]) -> bool:
        """Whether cancels of ``order_ids`` are refused, and said to be: the instrument is
        quarantined, one of them only reduces, and no close of it is under way that they are
        part of."""
        key = str(instrument_id)
        if (
            key not in self._frozen
            or self._being_closed(instrument_id)
            or any(exemption.covers(key, order_ids) for exemption in self._exempt)
        ):
            return False
        kept = sorted(i for i in order_ids if self._only_reduces(instrument_id, i))
        if not kept:
            return False
        self._strategy.log.warning(
            f"[{key}] A cancel of {', '.join(kept)} is not sent: the instrument is quarantined "
            "and what only reduces its position stays",
            color=LogColor.YELLOW,
        )
        return True

    def _only_reduces(self, instrument_id: InstrumentId, order_id: str) -> bool:
        """Whether an order can only take exposure away (``order_only_reduces``). A slot
        order does by what it is for, also where the account that would show it cannot be
        read; one the cache does not have is not known to add anything."""
        s = self._strategy
        order = s.cache.order(ClientOrderId(order_id))
        if order is None:
            return True
        ctx = s._contexts.get(instrument_id)
        if ctx is not None and self.is_slot_order(ctx, order.client_order_id):
            return True
        return order_only_reduces(
            order,
            cash_account=read_cash_account(s.cache, instrument_id, s.log.warning),
            strategy_id=s.strategy_id,
        )

    def refuses_change(self, order_ids: Iterable[ClientOrderId]) -> bool:
        """Whether changing the orders ``order_ids`` in place is refused, and said to be: the
        start has not judged what it found, or one is a quarantined instrument's, whose stop
        would be loosened or made smaller by it. The slots never change an order. One the
        cache does not have may be anybody's while anything is quarantined."""
        ids = [str(order_id) for order_id in order_ids]
        if self._unjudged:
            return self._refused_in_start(f"A change of {', '.join(ids)}")
        if not self._frozen:
            return False
        kept: list[str] = []
        for key in ids:
            order = self._strategy.cache.order(ClientOrderId(key))
            if order is None or str(order.instrument_id) in self._frozen:
                kept.append(key)
        if not kept:
            return False
        self._strategy.log.error(
            f"A change of {', '.join(ids)} is not sent: {', '.join(kept)} may be an order of a "
            "quarantined instrument, and what rests for one stays as it is",
            color=LogColor.RED,
        )
        return True

    def close_built(self, order: Order) -> None:
        """``order``, about to be submitted, was built by the strategy to close the position
        of its instrument. It may go out for a quarantined one, whenever it arrives: whoever
        stands between the strategy and the venue may send it on later. The leave is this
        order's alone (``_closes_position``), and gone once it was refused. In its plain form
        it may only close with nothing quarantined either (``_plain_close``). After a start
        that failed before it judged anything, only a flatten and an emergency close get it."""
        if self._start_failed and not self._being_closed(order.instrument_id):
            return
        cache = self._strategy.cache
        for key in list(self._closes):
            sent = cache.order(ClientOrderId(key))
            if sent is not None and sent.is_closed:
                del self._closes[key]
                self._exits.discard(key)
        self._closes[str(order.client_order_id)] = str(order.instrument_id)

    def exit_built(self, order: Order) -> None:
        """``order``, about to be submitted, was built to do what an exit signal of the
        strategy's asks: close the position, or a part of it. It counts among the closes under
        way and, in its plain form, is measured like them whenever it arrives, by its own
        size. For a quarantined instrument it gets no leave."""
        self.close_built(order)
        self._exits.add(str(order.client_order_id))

    def _closes_position(self, instrument_id: InstrumentId, order: Order) -> bool:
        """Whether ``order`` is a close the strategy built, of all of the position or a part,
        and can only close: against the position as it is now, and with every other such close
        still working no larger than it."""
        cache, own = self._strategy.cache, str(order.client_order_id)
        key = str(instrument_id)
        if self._closes.get(own) != key:
            return False
        held = cache.positions_open(instrument_id=instrument_id)
        if not held or order.side != stop_side(held[0].is_long):
            return False
        working = Decimal("0")
        for other, closes in self._closes.items():
            counts = closes == key and other != own
            sent = cache.order(ClientOrderId(other)) if counts else None
            if sent is not None and not sent.is_closed:
                working += _decimal(sent.leaves_qty)
        return working + _decimal(order.quantity) <= _decimal(held[0].quantity)

    def _plain_close(self, order: Order) -> bool:
        """Whether ``order`` is a close the strategy built that a venue would not keep from
        opening the other side: it is not reduce-only. Only where slots protect the position,
        whose stop may have closed it before the close arrives."""
        return (
            self._strategy._mode.uses_strategy_stops
            and str(order.client_order_id) in self._closes
            and not order.is_reduce_only
        )

    def refuses_order(
        self, instrument_id: InstrumentId, order: Order, *, listed: bool = False
    ) -> bool:
        """Whether ``order`` is refused, and said to be. ``listed``: it came in a list.

        So it is if the start has not judged what it found and it is no slot's; if the
        instrument is quarantined and it is neither a guard nor a close the strategy built
        (``close_built``) and submitted by itself; and, quarantined or not, if it is such a
        close, or an exit's (``exit_built``), in its plain form and came in a list or would do
        more than close.
        All are known by their ids for as long as they are one: whoever stands between the
        strategy and the venue may send them on later. A slot order that no slot and no guard
        is known by any more is refused when it is sent on so late, and during the runner's
        flatten every slot order is."""
        key = str(instrument_id)
        order_id = order.client_order_id
        ctx = self._strategy._contexts.get(instrument_id)
        tracked = ctx is not None and order_id in ctx.protective_slots.tracked_order_ids()
        if (
            self._unjudged
            and not tracked
            and not (
                self._start_failed and not listed and self._closes_position(instrument_id, order)
            )
        ):
            return self._refused_in_start(f"[{key}] Order {order_id}")
        if (self.flattening or not tracked) and (
            ctx is not None and self.is_slot_order(ctx, order_id)
        ):
            why = (
                "the runner is closing the position before a stop"
                if self.flattening
                else "no slot knows it any more: another is in its place, or the position is gone"
            )
            self._strategy.log.warning(
                f"[{key}] Slot order {order_id} is not sent: {why}", color=LogColor.YELLOW
            )
            return True
        quarantined = key in self._frozen
        if quarantined:
            if ctx is not None and ctx.protective_slots.is_guard(order_id):
                return False
        elif not self._plain_close(order):
            return False
        no_leave = listed or (quarantined and str(order_id) in self._exits)
        if not no_leave and self._closes_position(instrument_id, order):
            return False
        if str(order_id) in self._closes:
            # Whoever asked for it is told that it did not go, and may ask for another.
            self._closes[str(order_id)] = ""
        self._strategy.log.error(
            f"[{key}] Order {order_id} is not sent: "
            + (
                "the instrument is quarantined"
                if quarantined
                else "it was built to close a position, is not reduce-only and came in a list"
                if listed
                else "it was built to close a position and would do more than close what is "
                "held now"
            ),
            color=LogColor.RED,
        )
        return True

    def _frozen_section(self, key: str) -> SectionRecord:
        """The quarantined section, having taken in what was written ahead for it: once
        committed, only the section still says so."""
        pending = self._pending.get(key)
        if pending is not None:
            self._frozen[key] = self._apply(self._frozen[key], pending, frozen=True)
        return self._frozen[key]

    # ---- the commit -----------------------------------------------------------------

    def _commit(self) -> None:
        document = self._compose()
        if (
            not self._force_commit
            and not self._write_failed
            and document.same_content(self._on_disk)
        ):
            # What is on disk is the whole state already: it is what was committed.
            self._baseline = self._on_disk
            self._pending.clear()
            self._ended.clear()
            return
        written = self._write(document)
        if written is _Written.FAILED:
            # What was written ahead stays in every later write until a commit lands.
            return
        self._force_commit = False
        self._baseline = self._on_disk
        self._pending.clear()
        self._ended.clear()
        if written is _Written.DURABLE and self._write_failed:
            self._lift_write_failure()

    def _compose(self) -> Checkpoint:
        s = self._strategy
        configured: set[str] = set()
        sections: list[SectionRecord] = []
        tracked: set[str] = set()
        for ctx in s._contexts.values():
            tracked.update(str(order_id) for order_id in ctx.protective_slots.tracked_order_ids())
        # What is remembered about orders goes with the orders.
        self._cancelled &= tracked
        self._facts = {key: fact for key, fact in self._facts.items() if key in tracked}
        for ctx in s._contexts.values():
            key = str(ctx.instrument_id)
            configured.add(key)
            if key not in self._frozen:
                sections.append(self._build(ctx))
                continue
            slots = ctx.protective_slots
            frozen = self._frozen_section(key)
            self._frozen[key] = replace(
                frozen,
                guards=self._guards_now(ctx, frozen.guards),
                next_sequence=max(frozen.next_sequence, slots.next_sequence),
                last_cycle=max(frozen.last_cycle, slots.last_cycle),
            )
            sections.append(self._frozen[key])
        if self._loaded is not None:
            # An instrument the checkpoint knows and the configuration does not is kept
            # as it was found.
            sections.extend(
                section
                for section in self._loaded.sections
                if section.instrument_id not in configured
            )
        base = self._empty()
        return replace(
            base,
            cycle_floor=s._protective_stops.cycle_floor,
            sections=tuple(sorted(sections, key=lambda section: section.instrument_id)),
        )

    def _guards_now(
        self, ctx: PairContext, guards: tuple[OrderRecord, ...]
    ) -> tuple[OrderRecord, ...]:
        """``guards`` as they are now, without those that are done."""
        found: list[OrderRecord] = []
        for record in guards:
            order_id = ClientOrderId(record.order_id)
            order = self._strategy.cache.order(order_id)
            if order is None:
                if ctx.protective_slots.is_guard(order_id):
                    found.append(record)
            elif not order.is_closed:
                found.append(
                    replace(
                        record,
                        quantity=_decimal(order.quantity),
                        leaves=_decimal(order.leaves_qty),
                    )
                )
        return tuple(found)

    def _empty(self) -> Checkpoint:
        strategy_id = str(self._strategy.strategy_id)
        return Checkpoint(strategy_id=strategy_id, owner=owner_token(strategy_id))

    def _write(self, document: Checkpoint) -> _Written:
        s = self._strategy
        directory = self._directory
        if directory is None or not self._writable:
            return _Written.FAILED
        stamped = replace(
            document,
            write_sequence=self._write_sequence + 1,
            written_at=_iso(s.clock.timestamp_ns()),
        )
        try:
            self.writer(directory, encode_checkpoint(stamped))
        except CheckpointNotDurable as exc:
            # The file reads as the new version already: what comes next builds on it.
            self._write_sequence += 1
            self._on_disk = stamped
            self._note_write_failure(f"{type(exc).__name__}: {exc}")
            return _Written.IN_PLACE
        except OSError as exc:
            self._note_write_failure(f"{type(exc).__name__}: {exc}")
            return _Written.FAILED
        self._write_sequence += 1
        self._on_disk = stamped
        self._durable = stamped
        return _Written.DURABLE

    def _note_write_failure(self, why: str) -> None:
        s = self._strategy
        if not self._write_failed:
            s.log.error(
                f"The slot checkpoint could not be written ({why}); new risk is paused "
                "until it can be, replacing stops and cancels of slot orders are held back",
                color=LogColor.RED,
            )
        self._write_failed = True
        s.pause(BlockReason.PERSISTENCE_UNAVAILABLE, None, why)

    def _lift_write_failure(self) -> None:
        self._write_failed = False
        self._strategy.lift_block(BlockReason.PERSISTENCE_UNAVAILABLE)
        self._strategy.log.warning(
            "The slot checkpoint is written again; the pause for it is lifted",
            color=LogColor.YELLOW,
        )

    # ---- the section from memory ----------------------------------------------------

    def _build(self, ctx: PairContext) -> SectionRecord:
        s = self._strategy
        slots = ctx.protective_slots
        key = str(ctx.instrument_id)
        instrument = s.cache.instrument(ctx.instrument_id)
        tick = _decimal(instrument.price_increment) if instrument is not None else None
        position: PositionRecord | None = None
        if slots.held_quantity > 0 and slots.held_long is not None:
            position = PositionRecord(
                side="LONG" if slots.held_long else "SHORT",
                quantity=slots.held_quantity,
                average=slots.held_average,
                tick=tick,
            )
        orders: list[OrderRecord] = []
        for order_id in slots.order_ids():
            name = slots.owner_of(order_id) or ""
            state: OrderState = "superseded" if order_id in slots.superseded else "live"
            orders.append(self._order_record(order_id, name, state))
        for order_id in slots.retired_ids():
            orders.append(
                self._order_record(order_id, slots.retired_from(order_id) or "", "retired")
            )
        return SectionRecord(
            instrument_id=key,
            state="open" if position is not None else "flat",
            position=position,
            cycle=slots.cycle,
            next_sequence=slots.next_sequence,
            last_cycle=slots.last_cycle,
            slots=tuple(self._slot_record(slot) for slot in slots.all_slots()),
            orders=tuple(sorted(orders, key=lambda record: record.order_id)),
            replacements=tuple(
                self._replacement_record(name, replacement)
                for name, replacement in sorted(slots.replacements().items())
            ),
        )

    def _order_record(self, order_id: ClientOrderId, slot: str, state: OrderState) -> OrderRecord:
        key = str(order_id)
        known = self._facts.get(key)
        order = self._strategy.cache.order(order_id)
        if order is not None:
            order_type = order.order_type.name
            trigger = (
                _decimal(order.trigger_price)
                if order.order_type == OrderType.STOP_MARKET and order.trigger_price is not None
                else None
            )
            record = OrderRecord(
                order_id=key,
                slot=slot,
                side=order.side.name,
                order_type=order_type,
                trigger_price=trigger,
                quantity=_decimal(order.quantity),
                leaves=_decimal(order.leaves_qty),
            )
        elif known is not None:
            record = known
        else:
            raise _UnknownOrder(
                f"slot order {key} is known to neither the cache nor what was written for it"
            )
        return replace(record, slot=slot, state=state, cancel_requested=key in self._cancelled)

    @staticmethod
    def _slot_record(slot: ProtectiveSlot) -> SlotRecord:
        return SlotRecord(
            name=slot.name,
            kind=slot.kind.value,
            quantity=slot.quantity,
            entry_quantity=slot.entry_quantity,
            entry_average=slot.entry_average,
            fallback_average=slot.fallback_average,
            carried_bound=slot.carried_bound,
            carried_quantity=slot.carried_quantity,
            stop_price=slot.stop_price,
            cost_source="carried" if slot.carried_bound is not None else "fills",
        )

    @staticmethod
    def _replacement_record(slot: str, replacement: Replacement) -> ReplacementRecord:
        queued_price, queued_reason = (
            replacement.queued if replacement.queued is not None else (None, None)
        )
        return ReplacementRecord(
            slot=slot,
            incoming=str(replacement.incoming),
            price=replacement.price,
            retiring=tuple(str(order_id) for order_id in replacement.retiring),
            accepted=replacement.accepted,
            started_ns=replacement.started_ns,
            queued_price=queued_price,
            queued_loosen_reason=queued_reason,
        )
