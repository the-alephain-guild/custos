"""What a person on the runner's host may change about a running deployment.

These run inside the daemon, for :mod:`custos.core.runner_control`. A change is recorded and
signed in one transaction before the running node follows it, except that a deployment
becomes reduce-only in the node first: that only narrows what it may do.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID, uuid4
from weakref import WeakValueDictionary

from custos.core.log import get_logger
from custos.core.planned_restart import (
    HOST_MAINTENANCE,
    PlannedRestartsUsedUp,
    register,
)
from custos.core.reduce_only import (
    ReduceOnly,
    ReduceOnlyRefused,
    enter_on_request,
    release,
)
from custos.core.runner_control import ControlHandler, ControlRefused
from custos.core.runner_fact import RunnerFactAuthority
from custos.core.utc_time import render_utc_nanos

if TYPE_CHECKING:
    from custos.core.runner_command_runtime import RunningDeployment
    from custos.core.runner_fact import RunnerStateStore

_log = get_logger("custos.deployment-controls")

COMPONENT = "custos.reduce_only"
_LONGEST = {"operator": 128, "reason": 500}


class ControlledRuntime(Protocol):
    def running_deployments(self) -> tuple[RunningDeployment, ...]: ...

    def running_deployment(self, instance: UUID) -> RunningDeployment | None: ...

    def holding(self, instance: UUID) -> AbstractAsyncContextManager[bool]: ...


class ControlledHost(Protocol):
    def takeover_in_progress(self, instance: str) -> bool: ...

    def enter_reduce_only(self, instance: str, identity: UUID) -> None: ...

    def leave_reduce_only(self, instance: str, identity: UUID) -> None: ...

    def withdraw_added_exposure(self, instance: str, reason: str) -> int | None: ...

    def new_exposure_refusals(self, instance: str) -> tuple[str, ...]: ...

    def drawdown_stop(self, instance: str) -> Mapping[str, str] | None: ...

    def reset_drawdown_peak(
        self, instance: str, *, operator: str, reason: str
    ) -> Mapping[str, Any]: ...


@dataclass(frozen=True, slots=True, repr=False)
class _PendingHold:
    fingerprint: str
    operator: str
    reason: str


class _HoldChanges:
    """One deployment's overlapping commands in the daemon event loop."""

    def __init__(self) -> None:
        self.writes = asyncio.Lock()
        self.requests = 0

    def check_release(self, reviewed: int) -> None:
        if self.writes.locked() or self.requests != reviewed:
            raise ControlRefused(
                "deployment_busy",
                "reduce-only was requested during the review; check the deployment again",
            )


class DeploymentControls:
    def __init__(
        self,
        *,
        runtime: ControlledRuntime,
        host: ControlledHost,
        store: RunnerStateStore,
        authority_for: Callable[[Any], RunnerFactAuthority],
        compose: Callable[..., Mapping[str, Any]],
        differences: Callable[[RunningDeployment], Awaitable[tuple[str, ...]]],
        restart_refusal: Callable[[], Awaitable[str | None]],
    ) -> None:
        self._runtime = runtime
        self._host = host
        self._store = store
        self._authority_for = authority_for
        self._compose = compose
        # What the account, the books and the engine do not agree on now.
        self._differences = differences
        # Why a restart of this runner would not be admitted for live, or None.
        self._restart_refusal = restart_refusal
        self._pending: dict[UUID, _PendingHold] = {}
        self._holds: WeakValueDictionary[UUID, _HoldChanges] = WeakValueDictionary()

    def handlers(self) -> dict[str, ControlHandler]:
        return {
            "show": self.show,
            "enter_reduce_only": self.enter_reduce_only,
            "release_reduce_only": self.release_reduce_only,
            "plan_restart": self.plan_restart,
            "reset_drawdown_peak": self.reset_drawdown_peak,
        }

    async def show(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        """What the other commands need to name, and what is in force now."""
        _arguments(arguments)
        rows = []
        for running in self._runtime.running_deployments():
            command = running.verified.command
            instance = command.deployment_instance_id
            entered = await asyncio.to_thread(self._store.load_reduce_only_sync, instance)
            rows.append(
                {
                    "deployment_instance_id": str(instance),
                    "generation": command.generation,
                    "new_exposure_refused_by": list(
                        self._host.new_exposure_refusals(str(instance))
                    ),
                    "reduce_only": None
                    if entered is None
                    else {"takeover_id": str(entered.takeover_id), "cause": entered.cause},
                    "drawdown_stop": self._host.drawdown_stop(str(instance)),
                }
            )
        return {"deployments": rows}

    async def enter_reduce_only(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        """Block additions immediately, then confirm the signed record."""
        wanted = _arguments(arguments, "deployment_instance_id", "operator", "reason")
        instance = _identity(wanted, "deployment_instance_id")
        running = self._running(instance)
        changes = self._holds.setdefault(instance, _HoldChanges())
        changes.requests += 1
        # Do not wait for the venue check, signing, or an earlier commit to
        # stop new entries and ask for outstanding additions to be cancelled.
        self._host.enter_reduce_only(str(instance), uuid4())
        try:
            found = self._host.withdraw_added_exposure(str(instance), "reduce_only_requested")
        except Exception as error:  # noqa: BLE001 - persist the hold even if cancellation failed
            found = None
            _log.error(
                "runner_reduce_only_cancel_failed",
                deployment_instance_id=str(instance),
                error_type=type(error).__name__,
            )
        operator, reason = wanted["operator"], wanted["reason"]
        pending = _PendingHold(running.verified.command_fingerprint, operator, reason)
        async with changes.writes:
            # Retain no running context or venue credentials between attempts.
            self._pending[instance] = pending
            entered, changed = await self._record_hold(running, pending, retry=False)
        _log.warning(
            "runner_reduce_only_entered",
            deployment_instance_id=str(instance),
            takeover_id=str(entered.takeover_id),
            changed=changed,
            operator=operator,
            reason=reason,
        )
        return {
            "takeover_id": str(entered.takeover_id),
            "changed": changed,
            # Asked to be cancelled, which the venue has yet to do. None: could not be read.
            "orders_that_could_still_add": found,
        }

    async def _record_hold(
        self, running: RunningDeployment, pending: _PendingHold, *, retry: bool
    ) -> tuple[ReduceOnly, bool]:
        authority = self._authority_for(running.verified)
        entered, changed = await asyncio.to_thread(
            enter_on_request,
            self._store,
            authority,
            operator=pending.operator,
            reason=pending.reason,
            retry_fingerprint=pending.fingerprint if retry else None,
            signed=lambda identity: self._fact(
                authority, "reduce_only_entered", identity, pending.operator, pending.reason
            ),
        )
        self._host.enter_reduce_only(str(authority.deployment_instance_id), entered.takeover_id)
        self._pending.pop(authority.deployment_instance_id, None)
        return entered, changed

    async def retry_unrecorded(self) -> None:
        """Retry only the signed record. No venue action or release is replayed."""
        for instance, pending in tuple(self._pending.items()):
            changes = self._holds.setdefault(instance, _HoldChanges())
            if changes.writes.locked() or self._pending.get(instance) is not pending:
                continue
            try:
                async with self._runtime.holding(instance) as held:
                    if not held or self._host.takeover_in_progress(str(instance)):
                        continue
                    async with changes.writes:
                        if self._pending.get(instance) is not pending:
                            continue
                        running = self._runtime.running_deployment(instance)
                        if (
                            running is None
                            or running.verified.command_fingerprint != pending.fingerprint
                        ):
                            self._pending.pop(instance)
                            _log.warning(
                                "runner_reduce_only_retry_superseded",
                                deployment_instance_id=str(instance),
                            )
                            continue
                        entered, changed = await self._record_hold(running, pending, retry=True)
                _log.info(
                    "runner_reduce_only_record_recovered",
                    deployment_instance_id=str(instance),
                    takeover_id=str(entered.takeover_id),
                    changed=changed,
                )
            except ReduceOnlyRefused:
                if self._pending.get(instance) is pending:
                    self._pending.pop(instance)
                _log.warning(
                    "runner_reduce_only_retry_superseded", deployment_instance_id=str(instance)
                )
            except Exception as error:  # noqa: BLE001 - a store fault must not stop the runner
                _log.error(
                    "runner_reduce_only_retry_failed",
                    deployment_instance_id=str(instance),
                    error_type=type(error).__name__,
                )

    async def release_reduce_only(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        """Let the deployment add to its position again, if nothing about it differs now."""
        wanted = _arguments(
            arguments, "deployment_instance_id", "generation", "takeover_id", "operator", "reason"
        )
        instance = _identity(wanted, "deployment_instance_id")
        identity = _identity(wanted, "takeover_id")
        operator, reason = wanted["operator"], wanted["reason"]
        async with self._runtime.holding(instance) as held:
            if not held or self._host.takeover_in_progress(str(instance)):
                raise ControlRefused(
                    "deployment_busy", "the deployment is being started, stopped or taken over"
                )
            running = self._running(instance)
            if running.verified.command.generation != wanted["generation"]:
                raise ControlRefused("generation_not_current", "another generation is running")
            changes = self._holds.setdefault(instance, _HoldChanges())
            if instance in self._pending:
                raise ControlRefused(
                    "reduce_only_not_recorded", "wait for the reduce-only record before release"
                )
            reviewed = changes.requests
            changes.check_release(reviewed)
            differences = await self._differences(running)
            changes.check_release(reviewed)
            _require_protection(differences)
            if differences:
                raise ControlRefused(
                    "positions_differ",
                    "the account, the runner's books and the engine disagree: "
                    + ", ".join(differences),
                )
            authority = self._authority_for(running.verified)
            # No network reads inside this lock. An emergency request arriving
            # during the commit has already installed a different local hold.
            async with changes.writes:
                try:
                    changed = await asyncio.to_thread(
                        release,
                        self._store,
                        authority,
                        identity,
                        operator=operator,
                        reason=reason,
                        signed=lambda named: self._fact(
                            authority, "reduce_only_released", named, operator, reason
                        ),
                    )
                except ReduceOnlyRefused as error:
                    raise ControlRefused(error.code, str(error)) from error
                self._host.leave_reduce_only(str(instance), identity)
        _log.warning(
            "runner_reduce_only_released",
            deployment_instance_id=str(instance),
            takeover_id=str(identity),
            changed=changed,
            operator=operator,
            reason=reason,
        )
        return {
            "takeover_id": str(identity),
            "changed": changed,
            # Each has its own way of ending; this command ends none of them.
            "still_refused_by": list(self._host.new_exposure_refusals(str(instance))),
        }

    async def reset_drawdown_peak(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        """End the stop after the maximum drawdown, and allow that drawdown once more.

        The strategy keeps the change itself, with who made it, before it goes by it.
        """
        wanted = _arguments(
            arguments, "deployment_instance_id", "generation", "stopped_at", "operator", "reason"
        )
        instance = _identity(wanted, "deployment_instance_id")
        operator, reason = wanted["operator"], wanted["reason"]
        async with self._runtime.holding(instance) as held:
            if not held or self._host.takeover_in_progress(str(instance)):
                raise ControlRefused(
                    "deployment_busy", "the deployment is being started, stopped or taken over"
                )
            running = self._running(instance)
            if running.verified.command.generation != wanted["generation"]:
                raise ControlRefused("generation_not_current", "another generation is running")
            stop = self._host.drawdown_stop(str(instance))
            if stop is None:
                raise ControlRefused("not_stopped", "no drawdown stop is in force")
            if stop["stopped_at"] != wanted["stopped_at"]:
                raise ControlRefused(
                    "stop_not_current", f"the stop in force is that of {stop['stopped_at']}"
                )
            authority = self._authority_for(running.verified)
            done = self._host.reset_drawdown_peak(str(instance), operator=operator, reason=reason)
            fields = {
                "stopped_at": stop["stopped_at"],
                "stopped_for": stop["reason"],
                **done,
                "operator": operator,
                "reason": reason,
            }
            _log.warning(
                "runner_drawdown_peak_reset", deployment_instance_id=str(instance), **fields
            )
            fact = self._compose(
                authority,
                level="WARN",
                component="custos.drawdown_stop",
                message="drawdown_peak_reset",
                structured_fields=fields,
                correlation_id=authority.deployment_instance_id,
            )
            # It is done and kept by now, so that failing to sign it cannot take it back.
            signed = await asyncio.to_thread(self._keep_fact, authority, fact)
        return {
            **done,
            "signed": signed,
            "still_refused_by": list(self._host.new_exposure_refusals(str(instance))),
        }

    def _keep_fact(self, authority: RunnerFactAuthority, fact: Mapping[str, Any]) -> bool:
        try:
            self._store._outbox.enqueue_sync(authority, self._store._identity, (fact,))
        except Exception as error:  # noqa: BLE001 - said in the answer and the local log
            _log.error("runner_drawdown_reset_not_signed", error_type=type(error).__name__)
            return False
        return True

    async def plan_restart(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        """Announce the runner's next restart for every deployment it runs. It stops nothing.

        A restart that would not bring a deployment back is said here, while it still runs.
        """
        wanted = _arguments(arguments, "cause", "operator", "reason")
        if wanted["cause"] != HOST_MAINTENANCE:
            raise ControlRefused("arguments_invalid", "cause is not usable")
        operator, reason = wanted["operator"], wanted["reason"]
        deployments = self._runtime.running_deployments()
        if not deployments:
            raise ControlRefused("deployment_not_running", "this runner runs no deployment")
        if any(str(row.verified.command.trading_mode) == "live" for row in deployments):
            code = await self._restart_refusal()
            if code is not None:
                raise ControlRefused("restart_not_admitted", f"a restart would be refused: {code}")
        for running in deployments:
            instance = running.verified.command.deployment_instance_id
            async with self._runtime.holding(instance) as held:
                if not held or self._host.takeover_in_progress(str(instance)):
                    raise ControlRefused(
                        "deployment_busy", "a deployment is being started, stopped or taken over"
                    )
                differences = await self._differences(running)
                # A fresh daemon cannot inherit a hold that exists only in memory.
                if "reduce_only" in self._host.new_exposure_refusals(str(instance)):
                    recorded = await asyncio.to_thread(self._store.load_reduce_only_sync, instance)
                    if recorded is None:
                        raise ControlRefused(
                            "reduce_only_not_recorded",
                            f"{instance} has an unrecorded reduce-only hold; verify storage and signing before restart",
                        )
            _require_protection(differences)
            if differences:
                raise ControlRefused(
                    "positions_differ",
                    f"{instance} would not be taken over again: " + ", ".join(differences),
                )
        rows = []
        for running in deployments:
            try:
                planned = await asyncio.to_thread(
                    register,
                    self._store,
                    self._authority_for(running.verified),
                    running.verified.command_fingerprint,
                    operator=operator,
                    reason=reason,
                )
            except PlannedRestartsUsedUp as error:
                raise ControlRefused("planned_restarts_used_up", str(error)) from error
            instance = str(running.verified.command.deployment_instance_id)
            _log.warning(
                "runner_planned_restart_registered",
                deployment_instance_id=instance,
                operator=operator,
                reason=reason,
                left=planned.left,
            )
            rows.append(
                {
                    "deployment_instance_id": instance,
                    "valid_until": render_utc_nanos(planned.valid_until_ns),
                    "left": planned.left,
                }
            )
        return {"deployments": rows}

    def _running(self, instance: UUID) -> RunningDeployment:
        running = self._runtime.running_deployment(instance)
        if running is None:
            raise ControlRefused(
                "deployment_not_running", "no such deployment is running on this runner"
            )
        return running

    def _fact(
        self,
        authority: RunnerFactAuthority,
        message: str,
        identity: UUID,
        operator: str,
        reason: str,
    ) -> Mapping[str, Any]:
        return self._compose(
            authority,
            level="WARN",
            component=COMPONENT,
            message=message,
            structured_fields={
                "takeover_id": str(identity),
                "operator": operator,
                "reason": reason,
            },
            correlation_id=authority.deployment_instance_id,
        )


def _require_protection(differences: tuple[str, ...]) -> None:
    if "position_protection_unconfirmed" in differences:
        raise ControlRefused(
            "position_protection_unconfirmed",
            "The runner could not confirm stop coverage for the whole position. Check the open stops at the venue before retrying.",
        )


def _arguments(arguments: Mapping[str, Any], *names: str) -> dict[str, Any]:
    """The arguments, exactly these, each of the type its name stands for."""
    if set(arguments) != set(names):
        raise ControlRefused("arguments_invalid", "the command has other arguments")
    for name in names:
        value = arguments[name]
        if name == "generation":
            valid = type(value) is int and value > 0
        else:
            valid = (
                type(value) is str
                and 0 < len(value.strip()) <= _LONGEST.get(name, 64)
                and value.isprintable()
            )
        if not valid:
            raise ControlRefused("arguments_invalid", f"{name} is not usable")
    return dict(arguments)


def _identity(arguments: Mapping[str, Any], name: str) -> UUID:
    try:
        return UUID(arguments[name])
    except ValueError as error:
        raise ControlRefused("arguments_invalid", f"{name} is not usable") from error


__all__ = ["COMPONENT", "DeploymentControls"]
