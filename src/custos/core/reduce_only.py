"""A deployment that may close its position but not add to it, until a person says so.

Every takeover ends in this state, and a person can ask for it. It is kept in the runner's
store, so ending the process does not lift it. At most one entry of a deployment is open.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID, uuid4, uuid5

if TYPE_CHECKING:
    from custos.core.platform_process_fence import PlatformProcessLease
    from custos.core.runner_fact import RunnerFactAuthority, RunnerStateStore

REDUCE_ONLY_REFUSAL = "custos_runner_reduce_only"
_SUPERSEDED = "superseded"
# The signed record of a change, made for the id it is recorded under.
SignedChange = Callable[[UUID], Mapping[str, Any]]


@dataclass(frozen=True, slots=True)
class ReduceOnly:
    takeover_id: UUID
    generation: int
    cause: Literal["takeover", "operator"]
    entered_at_ns: int


class ReduceOnlyRefused(RuntimeError):
    """The request does not fit the state the deployment is in; nothing was changed."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def takeover_id(lease: PlatformProcessLease) -> UUID:
    """The identity of the takeover this process lease ends in; the same whenever asked."""
    authority = lease.authority
    return uuid5(
        authority.deployment_instance_id,
        f"takeover:{authority.generation}:{lease.owner_id}:{lease.process_epoch}",
    )


def enter(
    connection: sqlite3.Connection,
    instance: UUID,
    generation: int,
    identity: UUID,
    cause: Literal["takeover", "operator"],
    *,
    operator: str | None = None,
    reason: str | None = None,
) -> None:
    """Enter within the caller's transaction. An entry still open gives way to this one."""
    now = time.time_ns()
    connection.execute(
        "UPDATE runner_reduce_only SET released_at_ns=?, released_by=? "
        "WHERE deployment_instance_id=? AND released_at_ns IS NULL",
        (now, _SUPERSEDED, str(instance)),
    )
    connection.execute(
        "INSERT INTO runner_reduce_only VALUES (?,?,?,?,?,?,?,NULL,NULL,NULL)",
        (str(identity), str(instance), generation, cause, operator, reason, now),
    )


def current(connection: sqlite3.Connection, instance: UUID) -> ReduceOnly | None:
    row = connection.execute(
        "SELECT takeover_id, generation, cause, entered_at_ns FROM runner_reduce_only "
        "WHERE deployment_instance_id=? AND released_at_ns IS NULL",
        (str(instance),),
    ).fetchone()
    if row is None:
        return None
    return ReduceOnly(
        UUID(row["takeover_id"]), row["generation"], row["cause"], row["entered_at_ns"]
    )


def _sign(
    store: RunnerStateStore,
    connection: sqlite3.Connection,
    authority: RunnerFactAuthority,
    fact: Mapping[str, Any],
) -> None:
    store._outbox._enqueue_in_transaction(connection, authority, store._identity, (fact,))


def enter_on_request(
    store: RunnerStateStore,
    authority: RunnerFactAuthority,
    *,
    operator: str,
    reason: str,
    signed: SignedChange,
    retry_fingerprint: str | None = None,
) -> tuple[ReduceOnly, bool]:
    """Enter because a person asks for it; one already in force stands. Second value: changed."""
    instance = authority.deployment_instance_id
    with store._outbox.scoped_connection(instance=instance, write=True) as connection:
        if retry_fingerprint is not None:
            # The next command may already be durable while the host still
            # reports its predecessor. Judge that race inside the same write.
            matching = connection.execute(
                "SELECT 1 FROM desired_deployments WHERE deployment_instance_id=? "
                "AND tenant_id=? AND runner_id=? AND trading_mode=? AND generation=? "
                "AND command_fingerprint=?",
                (
                    str(instance),
                    authority.tenant_id,
                    str(authority.runner_id),
                    authority.trading_mode,
                    authority.generation,
                    retry_fingerprint,
                ),
            ).fetchone()
            if matching is None:
                raise ReduceOnlyRefused(
                    "command_changed", "the original command is no longer current"
                )
        entered = current(connection, instance)
        if entered is not None:
            return entered, False
        identity = uuid4()
        enter(
            connection,
            instance,
            authority.generation,
            identity,
            "operator",
            operator=operator,
            reason=reason,
        )
        _sign(store, connection, authority, signed(identity))
        entered = current(connection, instance)
        assert entered is not None
        return entered, True


def release(
    store: RunnerStateStore,
    authority: RunnerFactAuthority,
    identity: UUID,
    *,
    operator: str,
    reason: str,
    signed: SignedChange,
) -> bool:
    """Let the deployment add exposure again, on the record; False if that was already done.

    ``identity`` names what is being released. One that has ended since, or that a later
    takeover replaced, releases nothing, whether or not it was released in its time.
    """
    instance = authority.deployment_instance_id
    with store._outbox.scoped_connection(instance=instance, write=True) as connection:
        entered = current(connection, instance)
        if entered is None:
            earlier = connection.execute(
                "SELECT released_by FROM runner_reduce_only "
                "WHERE takeover_id=? AND deployment_instance_id=? "
                "AND entered_at_ns=(SELECT max(entered_at_ns) FROM runner_reduce_only "
                "WHERE deployment_instance_id=?)",
                (str(identity), str(instance), str(instance)),
            ).fetchone()
            if earlier is not None:
                return False
            raise ReduceOnlyRefused(
                "reduce_only_not_in_force", "this deployment is not reduce-only"
            )
        if entered.takeover_id != identity:
            raise ReduceOnlyRefused(
                "takeover_id_not_current",
                f"the deployment is reduce-only under another id: {entered.takeover_id}",
            )
        # A crash found but not yet recovered from leaves this at another status, and the
        # takeover that follows enters again under its own id.
        applied = connection.execute(
            "SELECT generation, observed_status FROM applied_deployments "
            "WHERE deployment_instance_id=?",
            (str(instance),),
        ).fetchone()
        if applied is None or tuple(applied) != (authority.generation, "ready"):
            raise ReduceOnlyRefused(
                "deployment_not_ready", "the deployment is not recorded as running"
            )
        connection.execute(
            "UPDATE runner_reduce_only SET released_at_ns=?, released_by=?, release_reason=? "
            "WHERE takeover_id=?",
            (time.time_ns(), operator, reason, str(identity)),
        )
        _sign(store, connection, authority, signed(identity))
        return True


__all__ = [
    "REDUCE_ONLY_REFUSAL",
    "ReduceOnly",
    "ReduceOnlyRefused",
    "SignedChange",
    "current",
    "enter",
    "enter_on_request",
    "release",
    "takeover_id",
]
