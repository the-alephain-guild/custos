"""Sign command-channel changes on one active deployment of the affected mode."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from custos.core.log import get_logger
from custos.core.nats_client import CrucibleNatsClient
from custos.core.push_consumer import ASK_SECS
from custos.core.runner_control_consumer import RunnerControlConsumerV1
from custos.core.runner_fact import RunnerFactAuthority
from custos.core.runner_fact_producer import RunnerFactDeployment
from custos.core.runtime_log_fact import RunnerRuntimeLogEmitter

_log = get_logger("custos.command-channel")


@dataclass(slots=True)
class _Interruption:
    since: datetime
    id: UUID
    reported: bool = False


class CommandChannelReporter:
    """The broker can still publish facts when a command subscription disappears.

    The reporter has its own task: a slow command can be the reason for the alert.
    Never use a deployment in another mode or infer recovery from an empty startup
    snapshot. A replaced subscription can have lost history even if it is healthy.
    """

    def __init__(
        self,
        *,
        control: RunnerControlConsumerV1,
        clients: Mapping[str, CrucibleNatsClient],
        deployments: Callable[[], Sequence[RunnerFactDeployment]],
        logs: RunnerRuntimeLogEmitter,
    ) -> None:
        self._control = control
        self._clients = clients
        self._deployments = deployments
        self._logs = logs
        self._open: dict[str, _Interruption] = {}
        self._replaced: dict[str, datetime] = {}

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await self.observe()
            try:
                await asyncio.wait_for(stop.wait(), timeout=ASK_SECS)
            except TimeoutError:
                pass

    async def observe(self) -> None:
        active = self._deployments()
        for mode, client in self._clients.items():
            authority = next(
                (
                    d.authority
                    for d in active
                    if d.authority.trading_mode == mode == client.trading_mode
                    and d.authority.tenant_id == client.tenant_id
                    and str(d.authority.runner_id) == client.runner_id
                ),
                None,
            )
            if authority is None:
                continue
            replaced = client.consumer_replaced_at
            if replaced is not None and replaced != self._replaced.get(mode):
                if await self._send(
                    authority,
                    "runner_control_consumer_replaced",
                    uuid4(),
                    {"replaced_at": replaced.isoformat()},
                ):
                    self._replaced[mode] = replaced
            state = self._control.channel_status(mode)
            if state.overdue_since is not None and mode not in self._open:
                self._open[mode] = _Interruption(state.overdue_since, uuid4())
            outage = self._open.get(mode)
            if outage is None:
                continue
            fields = {"interruption_id": str(outage.id), "unheard_since": outage.since.isoformat()}
            if not outage.reported:
                outage.reported = await self._send(
                    authority, "runner_commands_unheard", outage.id, fields
                )
            if outage.reported and state.confirmed:
                if await self._send(authority, "runner_commands_heard_again", outage.id, fields):
                    del self._open[mode]

    async def _send(
        self,
        authority: RunnerFactAuthority,
        message: str,
        correlation: UUID,
        fields: dict[str, str],
    ) -> bool:
        try:
            await self._logs.emit(
                authority,
                component="custos.command_channel",
                level="INFO" if message == "runner_commands_heard_again" else "ERROR",
                message=message,
                structured_fields=fields,
                correlation_id=correlation,
            )
        except Exception as exc:  # noqa: BLE001 - retry independently of command handling
            _log.error(
                "runner_command_report_failed",
                trading_mode=authority.trading_mode,
                message=message,
                error_type=type(exc).__name__,
            )
            return False
        return True
