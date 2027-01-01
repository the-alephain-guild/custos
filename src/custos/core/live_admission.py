"""Keep judging the runtime admission while the runner runs.

The decision of the start does not change. What changes is the time, and the revocation
list on the host. So every start of a live deployment checks both again, and so does every
restart of one that crashed. Neither stops a deployment that runs: a regular check reports
what a person has to act on. Only a refused newer generation does, as every refusal of one.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from custos.contracts.runtime_candidate_receipts import CLOCK_SKEW
from custos.core.log import get_logger
from custos.core.runtime_admission import (
    Admission,
    AdmissionDecision,
    AdmissionInputs,
    evaluate,
    preflight,
    utc_text,
)
from custos.core.runtime_revocation import (
    VERIFIER_ERROR,
    AdmissionAlarms,
    Finding,
    Reading,
    RevocationLedger,
    look_at_list,
)

_log = get_logger("custos.live-admission")

Entry = Literal["delivery", "startup_recovery", "supervised_restart"]
CHECK_SECONDS = 300.0
LIST_EXPIRING = timedelta(hours=24)
PROMOTION_EXPIRING = timedelta(hours=72)
# What a start of a live deployment can be refused with. A signed list that is no list, and
# a list from the future, have no code of their own there.
_GATE_CODES = {
    "document_duplicate_key": VERIFIER_ERROR,
    "document_shape_differs": VERIFIER_ERROR,
    "timestamp_in_future": "revocation_window_invalid",
}


class LiveAdmission:
    """The admission of this process, asked before each start of a live deployment."""

    def __init__(
        self,
        admission: Admission,
        *,
        state_root: Path | None = None,
        capability: Path | None = None,
        alarms: AdmissionAlarms | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        pause: Callable[[float], None] = time.sleep,
    ) -> None:
        self.decision: AdmissionDecision = admission.decision
        self.alarms = alarms or AdmissionAlarms()
        self._inputs = admission.inputs
        self._state_root = state_root
        self._capability = capability
        self._clock = clock
        self._pause = pause
        self._mounted: AdmissionDecision = admission.decision
        self.ledger: RevocationLedger | None = None
        if admission.state_file is not None and admission.trusted_root is not None:
            list_path, bundle_path = self._inputs.revocation_list, self._inputs.revocation_bundle
            trusted_root = admission.trusted_root

            def look() -> Reading:
                return look_at_list(list_path, bundle_path, trusted_root, pause)  # type: ignore[arg-type]

            self.ledger = RevocationLedger(
                look=look,
                subject=admission.decision.subject(),
                state_file=admission.state_file,
                high_water=admission.high_water,
                current=admission.listing,
                alarms=self.alarms,
            )

    async def refusal(self, *, entry: Entry, verified: Any) -> str | None:
        """Why this deployment may not start now, or None. Asked before anything is touched."""
        code = await self._refusal()
        if code is not None:
            self._report_refusal(entry, verified, code)
        return code

    async def probe_refusal(self) -> str | None:
        """A probe can add risk. Its cancellation must not require admission."""
        return await self._refusal()

    async def restart_refusal(self) -> str | None:
        """Why a restart of this runner would not be admitted, or None. Writes nothing.

        What is mounted decides then, not what this process was started with.
        """
        if self._capability is None:
            return "admission_not_accepted"
        decision = await asyncio.to_thread(
            preflight,
            self._inputs,
            self._state_root,
            self._capability,
            now=self._clock(),
            pause=self._pause,
        )
        return None if decision.accepted else decision.reason_code

    async def _refusal(self) -> str | None:
        if not self.decision.accepted or self.ledger is None:
            # The reason is in the line and the event of the start.
            return "admission_not_accepted"
        finding = await self._look(self.ledger)
        if finding.revoked:
            return finding.revoked
        if finding.listing is None:
            return finding.issue or VERIFIER_ERROR
        now, expires_at = self._clock(), self.decision.promotion_expires_at
        if expires_at is None or now >= expires_at:
            return "promotion_receipt_expired"
        self._report_expiry(now, self._mounted.promotion_expires_at, finding.listing.expires_at)
        return "revocation_list_expired" if now >= finding.listing.expires_at else None

    async def withdrawn(self, *, verified: Any) -> str | None:
        """Whether a crashed live deployment must stay down. Asked before it is restarted.

        Only a revocation keeps it down. An old receipt or an unreadable list does not: the
        deployment was running, may hold a position, and has nobody else to look after it.
        """
        if self.ledger is None:
            return None
        finding = await self._look(self.ledger)
        if finding.revoked:
            self._report_refusal("supervised_restart", verified, finding.revoked)
            return finding.revoked
        now, kept = self._clock(), self.ledger.current
        if finding.listing is not None:
            self._report_expiry(now, self._mounted.promotion_expires_at, finding.listing.expires_at)
            return None
        overdue = 0 if kept is None else int((now - kept.expires_at).total_seconds())
        self.alarms.once(
            "error",
            "runtime_revocation_check_unavailable",
            verified=verified,
            reason_code=finding.issue,
            revocation_sequence=None if kept is None else kept.sequence,
            expired_for_seconds=max(0, overdue),
        )
        return None

    async def _look(self, ledger: RevocationLedger) -> Finding:
        """The lists as they are now. Either a list to rely on, or the code that says why not."""
        try:
            finding = await ledger.look()
        except Exception as error:  # noqa: BLE001 - what is known already still counts
            _log.error("runtime_revocation_check_failed", error_type=type(error).__name__)
            return Finding(ledger.revoked, VERIFIER_ERROR, None)
        issue, listing = finding.issue, finding.listing
        if listing is not None and listing.issued_at - self._clock() > CLOCK_SKEW:
            issue = "timestamp_in_future"
        if issue is None:
            return finding
        return Finding(finding.revoked, _GATE_CODES.get(issue, issue), None)

    def _report_refusal(self, entry: Entry, verified: Any, code: str) -> None:
        self.alarms.once(
            "error", "live_admission_gate_refused", verified=verified, entry=entry, reason_code=code
        )

    def _report_expiry(
        self, now: datetime, promotion: datetime | None, listing: datetime | None
    ) -> None:
        for event, expires_at, notice in (
            ("runtime_promotion_receipt_expiring", promotion, PROMOTION_EXPIRING),
            ("runtime_revocation_list_expiring", listing, LIST_EXPIRING),
        ):
            if expires_at is None:
                continue
            left = expires_at - now
            self.alarms.lasting(
                "warning",
                event,
                {"expires_at": utc_text(expires_at), "expired": left <= timedelta()}
                if left < notice
                else None,
                remaining_hours=int(left.total_seconds() // 3600),
            )

    async def check(self) -> None:
        """One regular look at what is mounted, as a restart right now would see it."""
        ledger = self.ledger
        if self.decision.outcome == "absent":
            return
        if ledger is not None:
            ledger.check_state_file()
        before = 0 if ledger is None else ledger.seen
        mounted = await asyncio.to_thread(
            evaluate,
            self._inputs,
            self._state_root,
            capability=self._capability,
            now=self._clock(),
            pause=self._pause,
        )
        finding = None if ledger is None else ledger.settle(mounted.reading, before)
        if ledger is not None and finding is None:
            return  # A newer list came in meanwhile. The next check reads it.
        self._mounted = decision = mounted.decision
        self._report_expiry(
            self._clock(), decision.promotion_expires_at, decision.revocation_expires_at
        )
        reason = decision.reason_code or (finding.issue if finding else None)
        self.alarms.lasting(
            "error",
            "runtime_admission_mounted_refused",
            None if reason is None else {"reason_code": reason},
            action="a restart now would refuse live: put the mounted admission files right",
        )
        self.alarms.lasting(
            "error",
            "runtime_admission_revoked",
            self._revoked(),
            action="live deployments keep running on a revoked runtime: stop them",
        )

    def _revoked(self) -> dict[str, Any] | None:
        ledger = self.ledger
        if ledger is None or ledger.current is None or ledger.revoked is None:
            return None
        return {"reason_code": ledger.revoked, "revocation_sequence": ledger.current.sequence}

    async def watch(self, stop: asyncio.Event, *, interval: float = CHECK_SECONDS) -> None:
        """Repeat the check until the runner stops. A failed check never ends the runner."""
        while not stop.is_set():
            try:
                await self.check()
            except Exception as error:  # noqa: BLE001 - the next check tries again
                _log.error("runtime_admission_check_failed", error_type=type(error).__name__)
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
            except TimeoutError:
                pass

    def health(self) -> dict[str, Any]:
        """What the readiness file says about live. Dates and codes, no path."""
        risk = self.ledger.restart_risk() if self.ledger is not None else None
        return {
            "live_admission": self.decision.summary(),
            "promotion_expires_at": utc_text(self.decision.promotion_expires_at),
            "runtime_admission": {
                "mounted": self._mounted.summary(),
                "mounted_promotion_expires_at": utc_text(self._mounted.promotion_expires_at),
                "revoked": self._revoked(),
                "restart_loses_revocations": bool(risk and risk.loses_revocations),
                "restart_would_be_refused": bool(risk and risk.would_be_refused),
            },
        }


def not_admitted() -> LiveAdmission:
    """No admission was given: live stays closed, and there is nothing to watch."""
    return LiveAdmission(evaluate(AdmissionInputs(), None))
