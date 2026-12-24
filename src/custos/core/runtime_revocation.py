"""Which runtime admissions were withdrawn, and never go back to an older answer.

Every list is a complete snapshot, so only the list with the highest number counts. This
process keeps the last list it verified, and a small file keeps the highest number across
restarts. Without that file a restart would accept an older list again.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from custos.artifacts.errors import ArtifactVerificationError
from custos.artifacts.sigstore_verifier import _read_stable_regular_file
from custos.contracts.runtime_admission_inputs import (
    POSITIVE,
    InputError,
    RevocationList,
    closed,
    parse_document,
)
from custos.core.log import get_logger
from custos.core.signed_admission import AdmissionRefused, read_revocation_list

_log = get_logger("custos.runtime-revocation")

STATE_FILE = Path("runtime-admission/revocation-sequence.json")
STATE_SCHEMA = closed(schema_version={"const": 1}, sequence=POSITIVE)
ROLLBACK = "revocation_sequence_rollback"
UNREADABLE = "revocation_state_unreadable"
VERIFIER_ERROR = "revocation_verifier_error"
# The host replaces the list and its bundle one after the other. A reader that comes in
# between sees a pair that does not match, and looks again after this long.
REREAD_SECONDS = 1.0
_REREAD = frozenset(
    {
        "input_missing_revocation_list",
        "input_missing_revocation_bundle",
        "revocation_signature_invalid",
    }
)
_REPEAT_SECONDS = 3600.0

# level, event, fields, verified command (None: every live deployment that runs) -> signed?
Sign = Callable[[str, str, Mapping[str, Any], Any], bool]


def read_input(path: Path, code: str) -> bytes:
    """The bytes of a regular file. Links are refused, so an atomic swap is a rename."""
    try:
        return _read_stable_regular_file(Path(path), code)
    except ArtifactVerificationError as error:
        raise AdmissionRefused(code, str(error)) from error


def read_high_water(path: Path) -> int:
    """The highest number seen, or 0 when no list was ever accepted here."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return 0
    except OSError as error:
        raise InputError(UNREADABLE) from error
    try:
        return int(parse_document(read_input(path, UNREADABLE), STATE_SCHEMA)["sequence"])
    except InputError as error:
        raise InputError(UNREADABLE) from error


def write_high_water(path: Path, sequence: int) -> None:
    """Replace the file in one step, and return only once it would survive a power loss."""
    directory = path.parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    raw = json.dumps({"schema_version": 1, "sequence": sequence}).encode()
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode=0o600
    )
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


@dataclass(frozen=True, slots=True)
class Reading:
    """One look at the mounted list: a verified list, or the code that says why not."""

    listing: RevocationList | None = None
    issue: str | None = None


def look_at_list(
    list_path: Path,
    bundle_path: Path,
    trusted_root: bytes,
    pause: Callable[[float], None] = time.sleep,
) -> Reading:
    """Read and verify the mounted list. Slow: call it outside the event loop."""

    def once() -> Reading:
        try:
            raw = read_input(list_path, "input_missing_revocation_list")
            bundle = read_input(bundle_path, "input_missing_revocation_bundle")
            return Reading(read_revocation_list(raw, bundle, trusted_root))
        except InputError as error:
            return Reading(issue=error.code)
        except Exception as error:  # noqa: BLE001 - reported as its own code, never raised
            _log.error("runtime_revocation_verifier_error", error_type=type(error).__name__)
            return Reading(issue=VERIFIER_ERROR)

    reading = once()
    if reading.issue in _REREAD:
        pause(REREAD_SECONDS)
        reading = once()
    return reading


class AdmissionAlarms:
    """Say what is wrong with the admission: always in the local log, and signed.

    A condition that lasts is signed when it begins or changes, and repeated in the local
    log every hour. Signed logs share one queue with fills and settlements.
    """

    def __init__(
        self, sign: Sign | None = None, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.sign = sign
        self._clock = clock
        self._said: dict[str, tuple[Any, float]] = {}
        self._signed: dict[str, Any] = {}

    def once(self, level: str, event: str, *, verified: Any = None, **fields: Any) -> None:
        self._write(level, event, verified, fields)
        self._attest(level, event, fields, verified)

    def lasting(
        self, level: str, event: str, state: Mapping[str, Any] | None, **detail: Any
    ) -> None:
        """Report a condition by its state. None ends it; ``detail`` may change unreported."""
        if state is None:
            self._said.pop(event, None)
            self._signed.pop(event, None)
            return
        key, fields = (level, dict(state)), {**state, **detail}
        said = self._said.get(event)
        if said is None or said[0] != key or self._clock() - said[1] >= _REPEAT_SECONDS:
            self._said[event] = (key, self._clock())
            self._write(level, event, None, fields)
        # With no live deployment there is nobody to sign for yet, so ask again next time.
        if self._signed.get(event) != key and self._attest(level, event, fields, None):
            self._signed[event] = key

    def _write(self, level: str, event: str, verified: Any, fields: Mapping[str, Any]) -> None:
        deployment = (
            {}
            if verified is None
            else {
                "deployment_instance_id": str(verified.command.deployment_instance_id),
                "generation": verified.command.generation,
            }
        )
        getattr(_log, level)(event, **deployment, **fields)

    def _attest(self, level: str, event: str, fields: Mapping[str, Any], verified: Any) -> bool:
        if self.sign is None:
            return False
        try:
            return self.sign(level, event, fields, verified)
        except Exception as error:  # noqa: BLE001 - a missing log entry changes no decision
            _log.error(
                "runtime_admission_fact_failed",
                admission_event=event,
                error_type=type(error).__name__,
            )
            return False


@dataclass(frozen=True, slots=True)
class Finding:
    """What the lists say now. A match counts before anything else."""

    revoked: str | None
    issue: str | None
    listing: RevocationList | None


@dataclass(frozen=True, slots=True)
class RestartRisk:
    # A restart now would forget a revocation this process has already seen.
    loses_revocations: bool
    # A restart now would be refused, because the mounted list cannot be read or verified.
    would_be_refused: bool


class RevocationLedger:
    """The one place that replaces the kept list and writes the highest number.

    Only the event loop calls it. Verification runs in a thread and returns its result
    here, so two readers can finish in any order without going back to an older list.
    """

    def __init__(
        self,
        *,
        look: Callable[[], Reading],
        subject: Mapping[str, str] | None,
        state_file: Path,
        high_water: int | None,
        current: RevocationList | None,
        alarms: AdmissionAlarms,
    ) -> None:
        self._look = look
        # The five identifiers of this process's own admission.
        self._subject = subject
        self._state_file = state_file
        # None: the file was unreadable at startup. Then it is left alone for a person to
        # repair, because nothing here knows how high the number was.
        self.high_water = high_water
        self.current = current
        self._alarms = alarms
        self._write_failed = False
        self._mounted_sequence = current.sequence if current else None
        self._mounted_issue: str | None = None

    @property
    def seen(self) -> int:
        return max(self.high_water or 0, self.current.sequence if self.current else 0)

    async def look(self) -> Finding:
        """Read the mounted list and judge it together with the kept one."""
        for _ in range(2):
            before = self.seen
            finding = self.settle(await asyncio.to_thread(self._look), before)
            if finding is not None:
                return finding
        # Overtaken twice: what was read last is older than what is known.
        return self._judge(None, ROLLBACK)

    def settle(self, reading: Reading, before: int) -> Finding | None:
        """Take in one reading. None: a newer list was accepted while this one was verified."""
        listing, issue = reading.listing, reading.issue
        self._mounted_issue = issue
        if listing is not None:
            self._mounted_sequence = listing.sequence
            if before <= listing.sequence < self.seen:
                return None
            if listing.sequence < self.seen:
                issue = ROLLBACK
        self._advance(listing if issue is None else self.current)
        return self._judge(listing, issue)

    def _advance(self, newest: RevocationList | None) -> None:
        """First the file, then the memory: a process that ends in between loses nothing."""
        if newest is None or self.high_water is None:
            return
        if self.high_water < newest.sequence:
            self._write(newest.sequence)
        self.current = newest

    def _write(self, sequence: int) -> bool:
        try:
            write_high_water(self._state_file, sequence)
        except OSError as error:
            self._write_failed = True
            self._alarms.lasting(
                "error",
                "revocation_state_write_failed",
                {"error_type": type(error).__name__},
                revocation_sequence=sequence,
            )
            return False
        self.high_water = sequence
        self._write_failed = False
        self._alarms.lasting("error", "revocation_state_write_failed", None)
        return True

    def _judge(self, listing: RevocationList | None, issue: str | None) -> Finding:
        lists = {row.sequence: row for row in (listing, self.current) if row is not None}
        newest = lists.pop(max(lists), None) if lists else None
        revoked = self._match(newest)
        older = next((row for row in lists.values() if self._match(row)), None)
        self._alarms.lasting(
            "error",
            "runtime_revocation_stale_hit",
            None
            if older is None or newest is None
            else {
                "reason_code": self._match(older),
                "stale_sequence": older.sequence,
                "revocation_sequence": newest.sequence,
            },
        )
        return Finding(revoked, issue, listing if issue is None else None)

    def _match(self, listing: RevocationList | None) -> str | None:
        if listing is None or self._subject is None:
            return None
        return listing.match(**self._subject)

    @property
    def revoked(self) -> str | None:
        """Whether the kept list names this process's own admission."""
        return self._match(self.current)

    def check_state_file(self) -> None:
        """Repair the file, or learn from it. Only the regular check reads it.

        The starts and restarts judge by the number in memory, which stays right when the
        file is damaged, so a damaged file never refuses a deployment by itself.
        """
        if self.high_water is None:
            return
        try:
            stored: int | None = read_high_water(self._state_file)
        except InputError:
            stored = None
        if stored is not None and stored > self.high_water:
            self._alarms.once(
                "error",
                "revocation_state_raised_externally",
                stored_sequence=stored,
                known_sequence=self.high_water,
            )
            self.high_water = stored
        elif self.current is not None and (stored is None or stored < self.high_water):
            if self._write(self.seen):
                self._alarms.once(
                    "error",
                    "revocation_state_rewritten",
                    stored_sequence=stored,
                    revocation_sequence=self.high_water,
                )

    def restart_risk(self) -> RestartRisk:
        known = self.current.sequence if self.current else 0
        behind = self._write_failed or (self.high_water or 0) < known
        older = self._mounted_sequence is not None and self._mounted_sequence < known
        return RestartRisk(
            loses_revocations=behind and older, would_be_refused=self._mounted_issue is not None
        )
