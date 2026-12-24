"""Tell the control plane when fills over a cap keep a runner from adding exposure.

A fill over the per-order or the total cap latches the whole runner in that trading mode, so
every deployment running in it reports the start and the end, once each. The latch is read
at an interval: what began and ended between two reads is reported as both.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import UUID, uuid4

from custos.core.log import get_logger
from custos.core.runner_fact import (
    FillCapReading,
    RunnerFactAuthority,
    RunnerFillCapLatch,
    runner_fact_event_id,
)

_log = get_logger("custos.runner_fill_cap")

COMPONENT = "custos.new_exposure"
HELD = "new_exposure_held"
RESUMED = "new_exposure_resumed"
ORDER_OVER_CAP = "order_fill_over_cap"
TOTAL_OVER_CAP = "notional_exceeded"


class _RunningDeployment(Protocol):
    @property
    def authority(self) -> RunnerFactAuthority: ...


class _RuntimeLogs(Protocol):
    async def emit(self, authority: RunnerFactAuthority, **event: Any) -> object: ...


class _FillCapLatches(Protocol):
    async def settle_fill_cap_latch(self, trading_mode: str) -> RunnerFillCapLatch | None: ...


@dataclass(frozen=True, slots=True)
class _Hold:
    hold_id: UUID
    latched_at_ns: int
    since_ns: int


@dataclass(slots=True)
class _Watched:
    """What one deployment has reported. ``read_at_ns`` is None until its first read is done."""

    held: dict[str, _Hold] = field(default_factory=dict)
    # The latch each reason was last reported for, so that its end is not taken for another.
    ended: dict[str, int] = field(default_factory=dict)
    read_at_ns: int | None = None


class RunnerFillCapReporter:
    """A report that fails is logged and tried again at the next read. It never stops the runner."""

    def __init__(
        self,
        *,
        deployments: Callable[[], Iterable[_RunningDeployment]],
        logs: _RuntimeLogs,
        latches: _FillCapLatches,
        now_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        self._deployments = deployments
        self._logs = logs
        self._latches = latches
        self._now_ns = now_ns
        self._watched: dict[RunnerFactAuthority, _Watched] = {}

    async def observe(self) -> None:
        """Lift what the books no longer bear out, and report what began or ended."""

        running = {deployment.authority for deployment in self._deployments()}
        # A run that ended says nothing of what still stood: the latch is still there.
        self._watched = {row: self._watched.get(row, _Watched()) for row in running}
        for trading_mode in sorted({authority.trading_mode for authority in running}):
            read_at_ns = self._now_ns()
            try:
                latch = await self._latches.settle_fill_cap_latch(trading_mode)
            except Exception as exc:  # noqa: BLE001 - the latch itself still refuses
                _log.error(
                    "runner_fill_cap_latch_unreadable",
                    trading_mode=trading_mode,
                    error_type=type(exc).__name__,
                )
                continue
            for authority, watched in self._watched.items():
                if authority.trading_mode == trading_mode:
                    await self._report_changes(authority, watched, latch, read_at_ns)

    async def _report_changes(
        self,
        authority: RunnerFactAuthority,
        watched: _Watched,
        latch: RunnerFillCapLatch | None,
        read_at_ns: int,
    ) -> None:
        readings = _readings(latch)
        try:
            for reason, hold in list(watched.held.items()):
                if (
                    latch is None
                    or latch.cleared_at_ns is not None
                    or reason not in readings
                    or latch.latched_at_ns != hold.latched_at_ns
                ):
                    ended_at_ns = read_at_ns
                    if latch is not None and latch.latched_at_ns == hold.latched_at_ns:
                        ended_at_ns = latch.cleared_at_ns or read_at_ns
                    await self._resumed(authority, reason, hold, ended_at_ns)
                    watched.ended[reason] = watched.held.pop(reason).latched_at_ns
            if latch is not None:
                for reason, reading in readings.items():
                    if reason not in watched.held:
                        await self._begin(authority, watched, latch, reason, reading, read_at_ns)
        except Exception as exc:  # noqa: BLE001 - a report must not hold up the runner
            _log.error(
                "runner_fill_cap_report_failed",
                deployment_instance_id=str(authority.deployment_instance_id),
                error_type=type(exc).__name__,
            )
            return
        watched.read_at_ns = read_at_ns

    async def _begin(
        self,
        authority: RunnerFactAuthority,
        watched: _Watched,
        latch: RunnerFillCapLatch,
        reason: str,
        reading: FillCapReading,
        read_at_ns: int,
    ) -> None:
        at_start = watched.read_at_ns is None
        new = not at_start and latch.latched_at_ns > watched.read_at_ns
        if latch.cleared_at_ns is not None and (
            not new or watched.ended.get(reason) == latch.latched_at_ns
        ):
            return
        hold = _Hold(
            hold_id=uuid4(),
            latched_at_ns=latch.latched_at_ns,
            # A second reason joins a latch that keeps the time of the first.
            since_ns=latch.latched_at_ns if new or at_start else read_at_ns,
        )
        await self._report(
            authority,
            HELD,
            hold,
            level="WARN",
            reason=reason,
            at_start=at_start,
            notional=format(reading.notional, "f"),
            limit=format(reading.limit, "f"),
        )
        watched.held[reason] = hold
        if latch.cleared_at_ns is not None:
            await self._resumed(authority, reason, hold, latch.cleared_at_ns)
            watched.ended[reason] = watched.held.pop(reason).latched_at_ns

    async def _resumed(
        self, authority: RunnerFactAuthority, reason: str, hold: _Hold, ended_at_ns: int
    ) -> None:
        seconds = max(0, ended_at_ns - hold.since_ns) // 1_000_000_000
        await self._report(
            authority, RESUMED, hold, level="INFO", reason=reason, detail=str(seconds)
        )

    async def _report(
        self,
        authority: RunnerFactAuthority,
        message: str,
        hold: _Hold,
        *,
        level: str,
        **fields: Any,
    ) -> None:
        fields = {"hold_id": str(hold.hold_id), **fields}
        await self._logs.emit(
            authority,
            level=level,
            component=COMPONENT,
            message=message,
            structured_fields=fields,
            correlation_id=runner_fact_event_id(authority.stream_key, message, str(hold.hold_id)),
        )
        say = _log.info if message == RESUMED else _log.warning
        say(
            f"runner_{message}",
            deployment_instance_id=str(authority.deployment_instance_id),
            **fields,
        )


def _readings(latch: RunnerFillCapLatch | None) -> dict[str, FillCapReading]:
    if latch is None:
        return {}
    named = {ORDER_OVER_CAP: latch.order, TOTAL_OVER_CAP: latch.total}
    return {reason: reading for reason, reading in named.items() if reading is not None}


__all__ = [
    "COMPONENT",
    "HELD",
    "ORDER_OVER_CAP",
    "RESUMED",
    "TOTAL_OVER_CAP",
    "RunnerFillCapReporter",
]
