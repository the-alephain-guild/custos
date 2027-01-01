"""Supervise single-flight order checks without cancelling their blocking venue work."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from custos.core.account_verification import AccountVerifier
from custos.core.live_admission import LiveAdmission
from custos.core.platform_process_fence import PlatformProcessRegistry
from custos.core.probe_fence import ProbeFence
from custos.core.probe_investigation import investigate
from custos.core.probe_resolution import settle_review
from custos.core.probe_risk import ProbeRisk
from custos.core.probe_worker import ProbeWorker
from custos.core.runner_fact import RunnerStateStore
from custos.core.runtime_revocation import AdmissionAlarms
from custos.engines.nautilus.binance_order_probe import BinanceProbeHost


@dataclass(frozen=True, slots=True)
class Poll:
    outcome: str
    urgent: bool


@dataclass(repr=False)
class ProbeSupervisor:
    worker: ProbeWorker
    stop: asyncio.Event
    admission: Callable[[], bool]
    alarms: AdmissionAlarms
    closing: threading.Event = field(default_factory=threading.Event)
    recheck: Callable[[AccountVerifier, Callable[[], datetime]], bool] | None = None
    settle: Callable[[AccountVerifier, Callable[[], datetime]], bool] | None = None

    investigating: threading.Event = field(default_factory=threading.Event)

    def _investigate_urgent(self) -> bool:
        """Read-only work must not suspend the cancellation retry clock."""
        try:
            if self.recheck and not self.closing.is_set() and not self.stop.is_set():
                self.recheck(self.worker.verifier, self.worker.clock)
            if self.settle and not self.closing.is_set() and not self.stop.is_set():
                self.settle(self.worker.verifier, self.worker.clock)
            return True
        except Exception:
            return False
        finally:
            self.investigating.clear()

    def poll(self, *, recovery_only: bool = False) -> Poll:
        """Consult rollout and signed policy only for new work, never to cancel."""
        try:
            status = self.worker.advance(allow_new=False)
            if (
                status == "idle"
                and not recovery_only
                and not self.closing.is_set()
                and not self.investigating.is_set()
            ):
                if self.admission() is True and not self.closing.is_set():
                    if self.recheck and self.recheck(self.worker.verifier, self.worker.clock):
                        status = "investigated"
                    elif not self.closing.is_set() and not self.stop.is_set():
                        status = self.worker.advance(allow_new=True)
                else:
                    status = "not_admitted"
        except Exception:
            # Errors may contain request parameters. Never copy exception text.
            status = "unavailable"
        try:
            urgent = self.worker.cancellation_pending()
        except Exception:
            return Poll("state_unavailable", True)
        if (
            self.recheck
            and status == "review_required"
            and not self.investigating.is_set()
            and not urgent
            and not recovery_only
            and not self.closing.is_set()
            and not self.stop.is_set()
        ):
            try:
                self.recheck(self.worker.verifier, self.worker.clock)
            except Exception:
                return Poll("unavailable", False)
        if (
            self.settle
            and not urgent
            and not self.investigating.is_set()
            and not recovery_only
            and not self.closing.is_set()
            and not self.stop.is_set()
        ):
            try:
                if self.settle(self.worker.verifier, self.worker.clock):
                    return Poll("reviewed", False)
            except Exception:
                return Poll("unavailable", urgent)
        return Poll(status, urgent)

    def report(self, poll: Poll) -> None:
        reason = "cancellation_pending" if poll.urgent else poll.outcome
        if poll.outcome == "state_unavailable":
            reason = poll.outcome
        alert = reason in {
            "state_unavailable",
            "cancellation_pending",
            "review_required",
            "unavailable",
        }
        self.alarms.lasting(
            "error", "order_probe_attention_required", {"reason_code": reason} if alert else None
        )

    async def run(self) -> None:
        """Don't let cancelling the asyncio task abandon a thread at the POST boundary."""
        delay = 1
        inflight: asyncio.Task[Poll] | None = None
        last = Poll("idle", False)
        enquiry: asyncio.Task[bool] | None = None
        next_enquiry = 0.0
        loop = asyncio.get_running_loop()
        try:
            while not self.stop.is_set():
                inflight = asyncio.create_task(asyncio.to_thread(self.poll))
                last = await asyncio.shield(inflight)
                inflight = None
                self.report(last)
                if enquiry is not None and enquiry.done():
                    ok = enquiry.result()
                    self.alarms.lasting(
                        "error",
                        "order_probe_investigation_unavailable",
                        None if ok else {"reason_code": "inquiry_failed"},
                    )
                    enquiry = None
                if last.urgent:
                    if (
                        self.recheck
                        and enquiry is None
                        and loop.time() >= next_enquiry
                        and not self.stop.is_set()
                    ):
                        self.investigating.set()
                        enquiry = asyncio.create_task(asyncio.to_thread(self._investigate_urgent))
                        next_enquiry = loop.time() + 60
                    wait = delay
                    delay = min(8, 2 * delay)
                else:
                    delay = 1
                    wait = 30 if last.outcome not in ("unavailable", "review_required") else 60
                try:
                    await asyncio.wait_for(self.stop.wait(), timeout=wait)
                except TimeoutError:
                    pass
        finally:
            self.closing.set()
            if inflight is not None:
                last = await asyncio.shield(inflight)
                self.report(last)
            # One last bounded observation/cancel. Durable ownership and the
            # reservation survive if the venue does not confirm before exit.
            if last.urgent or last.outcome == "idle":
                final = await asyncio.to_thread(self.poll, recovery_only=True)
                self.report(final)
            if enquiry is not None:
                await asyncio.shield(enquiry)


def has_probe_history(path: Path) -> bool:
    if path.is_symlink():
        raise ValueError("unsafe probe state file")
    if not path.exists():
        return False
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='order_probe_execution'"
        ).fetchone():
            return False
        return (
            db.execute(
                "SELECT 1 FROM order_probe_execution WHERE attempt IS NOT NULL OR stopped IS NOT NULL LIMIT 1"
            ).fetchone()
            is not None
        )


def recover_before_connect(verifier: AccountVerifier, registry: PlatformProcessRegistry) -> bool:
    """Cancel an interrupted attempt without waiting for network admission."""
    fence = ProbeFence(registry, verifier.database, verifier.client.credential.machine_key_id)
    host = BinanceProbeHost(fence, str(verifier.scope_id), lambda: False, None)
    worker = ProbeWorker(verifier, host, lambda: datetime.now(UTC))
    if worker.cancellation_pending():
        worker.advance(allow_new=False)
    return not worker.cancellation_pending()


def configured_supervisor(
    verifier: AccountVerifier,
    *,
    enabled: bool,
    registry: PlatformProcessRegistry | None,
    store: RunnerStateStore | None,
    admission: LiveAdmission,
    stop: asyncio.Event,
) -> ProbeSupervisor | None:
    if not enabled and not has_probe_history(verifier.database):
        return None
    if registry is None or store is None:
        raise ValueError(
            "probe execution and recovery require a registered platform and runner store"
        )
    risk = ProbeRisk(store)
    identity = verifier.client.credential
    fence = ProbeFence(registry, verifier.database, identity.machine_key_id)
    loop = asyncio.get_running_loop()
    closing_flag = threading.Event()

    def allowed() -> bool:
        if not enabled or stop.is_set() or closing_flag.is_set():
            return False
        future = asyncio.run_coroutine_threadsafe(admission.probe_refusal(), loop)
        try:
            if future.result(timeout=5) is not None:
                return False
        except Exception:
            future.cancel()
            return False
        return risk.ready() and not stop.is_set() and not closing_flag.is_set()

    host = BinanceProbeHost(fence, str(verifier.scope_id), allowed, risk)
    worker = ProbeWorker(verifier, host, lambda: datetime.now(UTC))
    return ProbeSupervisor(
        worker,
        stop,
        allowed,
        admission.alarms,
        closing_flag,
        investigate,
        lambda verifier, clock: settle_review(verifier, host, clock),
    )
