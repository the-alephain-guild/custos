"""A restart of the runner that a person announced, which uses up no restart of a deployment.

A deployment may be started again only so many times before it is given up, because an engine
that keeps failing must not go on. Maintenance of the host is no failure, so it is announced
first: the next start of the runner within the time announced uses the announcement up and
counts nothing. It is used once, whatever ended the runner, a crash included.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID, uuid4

from custos.core.runtime_log_fact import RuntimeLogRedactor, runtime_log_fact
from custos.core.utc_time import render_utc_nanos

if TYPE_CHECKING:
    from custos.core.runner_fact import RunnerFactAuthority, RunnerStateStore

HOST_MAINTENANCE = "host_maintenance"
COMPONENT = "custos.planned_restart"
# Shorter than what the documents of a live start must still be valid for when it is asked.
VALID_FOR_NS = 12 * 3600 * 10**9
PER_GENERATION = 3


@dataclass(frozen=True, slots=True)
class PlannedRestart:
    registration_id: UUID
    valid_until_ns: int
    # How many more may be announced for this generation.
    left: int


class PlannedRestartsUsedUp(RuntimeError):
    """This generation has been started again on announcement as often as it may be."""


def _open(connection: sqlite3.Connection, instance: UUID) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT * FROM runner_planned_restart WHERE deployment_instance_id=? AND outcome IS NULL",
        (str(instance),),
    ).fetchone()


def _end(
    connection: sqlite3.Connection, registration_id: str, outcome: Literal["used", "lapsed"]
) -> None:
    connection.execute(
        "UPDATE runner_planned_restart SET outcome=?, ended_at_ns=? WHERE registration_id=?",
        (outcome, time.time_ns(), registration_id),
    )


def _fact(
    authority: RunnerFactAuthority, message: str, *, level: str, **fields: Any
) -> dict[str, Any]:
    return runtime_log_fact(
        authority,
        redactor=RuntimeLogRedactor(),
        level=level,
        component=COMPONENT,
        message=message,
        structured_fields=fields,
        correlation_id=authority.deployment_instance_id,
    )


def _left(connection: sqlite3.Connection, instance: UUID, generation: int) -> int:
    (used,) = connection.execute(
        "SELECT count(*) FROM runner_planned_restart "
        "WHERE deployment_instance_id=? AND generation=?",
        (str(instance), generation),
    ).fetchone()
    return max(0, PER_GENERATION - used)


def register(
    store: RunnerStateStore,
    authority: RunnerFactAuthority,
    command_fingerprint: str,
    *,
    operator: str,
    reason: str,
) -> PlannedRestart:
    """Announce the next restart. One still open for this command only gets more time."""
    instance, now = authority.deployment_instance_id, time.time_ns()
    valid_until = now + VALID_FOR_NS
    with store._outbox.scoped_connection(instance=instance, write=True) as connection:
        found = _open(connection, instance)
        if found is not None and (
            found["valid_until_ns"] < now
            or found["generation"] != authority.generation
            or found["command_fingerprint"] != command_fingerprint
        ):
            _end(connection, found["registration_id"], "lapsed")
            found = None
        if found is not None:
            registration = found["registration_id"]
            connection.execute(
                "UPDATE runner_planned_restart SET valid_until_ns=?, operator=?, reason=? "
                "WHERE registration_id=?",
                (valid_until, operator, reason, registration),
            )
        else:
            if not _left(connection, instance, authority.generation):
                raise PlannedRestartsUsedUp(
                    f"{PER_GENERATION} restarts were announced for this generation already"
                )
            registration = str(uuid4())
            connection.execute(
                "INSERT INTO runner_planned_restart VALUES (?,?,?,?,?,?,?,?,?,NULL,NULL)",
                (
                    registration,
                    str(instance),
                    authority.generation,
                    command_fingerprint,
                    HOST_MAINTENANCE,
                    operator,
                    reason,
                    now,
                    valid_until,
                ),
            )
        left = _left(connection, instance, authority.generation)
        fact = _fact(
            authority,
            "planned_restart_registered",
            level="WARN",
            registration_id=registration,
            cause=HOST_MAINTENANCE,
            operator=operator,
            reason=reason,
            valid_until=render_utc_nanos(valid_until),
            left=left,
        )
        store._outbox._enqueue_in_transaction(connection, authority, store._identity, (fact,))
        return PlannedRestart(UUID(registration), valid_until, left)


def take(
    store: RunnerStateStore,
    connection: sqlite3.Connection,
    authority: RunnerFactAuthority,
    command_fingerprint: str,
) -> bool:
    """Within the transaction that records a restart of the runner: was it announced?"""
    found = _open(connection, authority.deployment_instance_id)
    if found is None:
        return False
    announced = (
        found["generation"] == authority.generation
        and found["command_fingerprint"] == command_fingerprint
        and time.time_ns() <= found["valid_until_ns"]
    )
    _end(connection, found["registration_id"], "used" if announced else "lapsed")
    fact = _fact(
        authority,
        "planned_restart_used" if announced else "planned_restart_lapsed",
        level="INFO" if announced else "WARN",
        registration_id=found["registration_id"],
        cause=found["cause"],
    )
    store._outbox._enqueue_in_transaction(connection, authority, store._identity, (fact,))
    return announced


__all__ = [
    "COMPONENT",
    "HOST_MAINTENANCE",
    "PER_GENERATION",
    "VALID_FOR_NS",
    "PlannedRestart",
    "PlannedRestartsUsedUp",
    "register",
    "take",
]
