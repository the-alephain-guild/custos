"""What a person on the runner's host may change about a running deployment.

These run inside the daemon, for :mod:`custos.core.runner_control`. A change is recorded and
signed in one transaction before the running node follows it, except that a deployment
becomes reduce-only in the node first: that only narrows what it may do.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID, uuid4

from custos.core.log import get_logger
from custos.core.reduce_only import (
    ReduceOnlyRefused,
    enter_on_request,
    release,
)
from custos.core.runner_control import ControlHandler, ControlRefused
from custos.core.runner_fact import RunnerFactAuthority

if TYPE_CHECKING:
    from custos.core.runner_command_runtime import RunningDeployment
    from custos.core.runner_fact import RunnerStateStore

_log = get_logger("custos.deployment-controls")

COMPONENT = "custos.reduce_only"
_LONGEST = {"operator": 128, "reason": 512}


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
    ) -> None:
        self._runtime = runtime
        self._host = host
        self._store = store
        self._authority_for = authority_for
        self._compose = compose
        # What the account, the books and the engine do not agree on now.
        self._differences = differences

    def handlers(self) -> dict[str, ControlHandler]:
        return {
            "show": self.show,
            "enter_reduce_only": self.enter_reduce_only,
            "release_reduce_only": self.release_reduce_only,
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
                }
            )
        return {"deployments": rows}

    async def enter_reduce_only(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        """Stop the deployment from adding to its position. It waits for nothing."""
        wanted = _arguments(arguments, "deployment_instance_id", "operator", "reason")
        instance = _identity(wanted, "deployment_instance_id")
        running = self._running(instance)
        authority = self._authority_for(running.verified)
        # Before the record: a record that cannot be written must not let an order through.
        provisional = uuid4()
        self._host.enter_reduce_only(str(instance), provisional)
        operator, reason = wanted["operator"], wanted["reason"]
        entered, changed = await asyncio.to_thread(
            enter_on_request,
            self._store,
            authority,
            operator=operator,
            reason=reason,
            signed=lambda identity: self._fact(
                authority, "reduce_only_entered", identity, operator, reason
            ),
        )
        self._host.enter_reduce_only(str(instance), entered.takeover_id)
        found = self._host.withdraw_added_exposure(str(instance), "reduce_only_requested")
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
            differences = await self._differences(running)
            if differences:
                raise ControlRefused(
                    "positions_differ",
                    "the account, the runner's books and the engine disagree: "
                    + ", ".join(differences),
                )
            authority = self._authority_for(running.verified)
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
