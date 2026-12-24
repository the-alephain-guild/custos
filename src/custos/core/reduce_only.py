"""A deployment that may close its position but not add to it, until a person says so.

Every takeover ends in this state, and a person can ask for it. It is kept in the runner's
store, so ending the process does not lift it. At most one entry of a deployment is open.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid5

if TYPE_CHECKING:
    from custos.core.platform_process_fence import PlatformProcessLease

REDUCE_ONLY_REFUSAL = "custos_runner_reduce_only"
_SUPERSEDED = "superseded"


@dataclass(frozen=True, slots=True)
class ReduceOnly:
    takeover_id: UUID
    generation: int
    cause: Literal["takeover", "operator"]
    entered_at_ns: int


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


__all__ = ["REDUCE_ONLY_REFUSAL", "ReduceOnly", "current", "enter", "takeover_id"]
