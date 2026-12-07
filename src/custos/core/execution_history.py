"""Versioned execution history with immutable source provenance."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict, dataclass
from typing import Literal
from uuid import UUID

from custos.core.runtime_authority import RuntimeAuthorityError, RuntimeStorageUnavailable

HistoryOrigin = Literal["offline_unsigned", "operator_permit", "platform_signed"]
_DIGEST = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class PlatformHistoryIdentity:
    tenant_id: str
    deployment_instance_id: UUID
    deployment_spec_digest: str

    def __post_init__(self) -> None:
        if (
            not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.tenant_id)
            or not isinstance(self.deployment_instance_id, UUID)
            or not _DIGEST.fullmatch(self.deployment_spec_digest)
        ):
            raise RuntimeAuthorityError("execution history platform identity is invalid")


@dataclass(frozen=True)
class ExecutionHistoryRun:
    run_id: UUID
    mode: str
    origin: HistoryOrigin
    account_scope: str
    connector: str
    strategy_digest: str
    configuration_digest: str
    platform: PlatformHistoryIdentity | None = None
    schema_version: Literal[1] = 1

    def __post_init__(self) -> None:
        if (
            not isinstance(self.run_id, UUID)
            or self.mode not in {"sandbox", "testnet", "live"}
            or self.origin not in {"offline_unsigned", "operator_permit", "platform_signed"}
            or (self.origin == "offline_unsigned" and self.mode == "live")
            or (self.origin == "platform_signed")
            != isinstance(self.platform, PlatformHistoryIdentity)
            or (self.origin != "platform_signed" and self.platform is not None)
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", self.connector)
            or type(self.schema_version) is not int
            or self.schema_version != 1
            or not all(
                _DIGEST.fullmatch(value)
                for value in (self.account_scope, self.strategy_digest, self.configuration_digest)
            )
        ):
            raise RuntimeAuthorityError("execution history run identity is invalid")

    def canonical_json(self) -> str:
        return json.dumps(asdict(self), default=str, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> ExecutionHistoryRun:
        fields = json.loads(raw)
        fields["run_id"] = UUID(fields["run_id"])
        if fields["platform"] is not None:
            platform = fields["platform"]
            platform["deployment_instance_id"] = UUID(platform["deployment_instance_id"])
            fields["platform"] = PlatformHistoryIdentity(**platform)
        return cls(**fields)


@dataclass(frozen=True)
class ExecutionHistoryEvent:
    sequence: int
    event_id: str
    kind: str
    payload_json: str
    result: str
    source_time_ns: int | None
    recorded_at_ns: int
    authorization_digest: str
    authorization_epoch: int
    process_generation: int


@dataclass(frozen=True)
class ExecutionHistoryBatch:
    run: ExecutionHistoryRun
    legacy_through: int
    head: int
    events: tuple[ExecutionHistoryEvent, ...]


def install_history_schema(connection: sqlite3.Connection) -> None:
    # SQLite executescript would commit the surrounding transaction before running DDL.
    connection.execute(
        """CREATE TABLE execution_history_run (
            run_id TEXT PRIMARY KEY REFERENCES execution_run(run_id),
            document TEXT NOT NULL,
            legacy_through INTEGER NOT NULL CHECK(legacy_through>=0),
            head INTEGER NOT NULL CHECK(head>=0)
        )"""
    )
    connection.execute(
        """CREATE TABLE execution_history_event (
            run_id TEXT NOT NULL REFERENCES execution_history_run(run_id),
            sequence INTEGER NOT NULL CHECK(sequence>0),
            execution_sequence INTEGER NOT NULL UNIQUE REFERENCES execution_event(sequence),
            recorded_at_ns INTEGER NOT NULL,
            authorization_digest TEXT NOT NULL,
            authorization_epoch INTEGER NOT NULL CHECK(authorization_epoch>0),
            process_generation INTEGER NOT NULL CHECK(process_generation>0),
            PRIMARY KEY(run_id,sequence)
        )"""
    )


def verify_history_schema(connection: sqlite3.Connection) -> None:
    tables = connection.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
        "AND name IN ('execution_history_run','execution_history_event')"
    ).fetchone()[0]
    if tables != 2:
        raise RuntimeStorageUnavailable("registered execution history tables are missing")


def bind_history_run(
    connection: sqlite3.Connection, history: ExecutionHistoryRun, *, initialize: bool
) -> None:
    run_id = str(history.run_id)
    row = connection.execute(
        "SELECT document FROM execution_history_run WHERE run_id=?", (run_id,)
    ).fetchone()
    document = history.canonical_json()
    if row is None:
        if not initialize:
            raise RuntimeStorageUnavailable("registered execution history run is missing")
        legacy_through = connection.execute(
            "SELECT COALESCE(MAX(sequence),0) FROM execution_event WHERE run_id=?", (run_id,)
        ).fetchone()[0]
        connection.execute(
            "INSERT INTO execution_history_run VALUES (?,?,?,0)",
            (run_id, document, legacy_through),
        )
    elif row[0] != document:
        raise RuntimeAuthorityError("execution history provenance conflicts with the bound run")


def capture_history_event(
    connection: sqlite3.Connection,
    *,
    run_id: UUID,
    execution_sequence: int,
    recorded_at_ns: int,
    authorization_digest: str,
    authorization_epoch: int,
    process_generation: int,
) -> None:
    row = connection.execute(
        """UPDATE execution_history_run SET head=head+1 WHERE run_id=?
           AND (head=0 OR EXISTS (
               SELECT 1 FROM execution_history_event
               WHERE run_id=execution_history_run.run_id AND sequence=execution_history_run.head
           )) RETURNING head""",
        (str(run_id),),
    ).fetchone()
    if row is None:
        raise RuntimeStorageUnavailable("execution history run or its durable head is missing")
    connection.execute(
        "INSERT INTO execution_history_event VALUES (?,?,?,?,?,?,?)",
        (
            str(run_id),
            row[0],
            execution_sequence,
            recorded_at_ns,
            authorization_digest,
            authorization_epoch,
            process_generation,
        ),
    )


def read_history(
    connection: sqlite3.Connection, run_id: UUID, *, after: int, limit: int
) -> ExecutionHistoryBatch:
    if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("execution history cursor or limit is invalid")
    row = connection.execute(
        "SELECT document,legacy_through,head FROM execution_history_run WHERE run_id=?",
        (str(run_id),),
    ).fetchone()
    if row is None:
        raise RuntimeStorageUnavailable("execution history run is not bound")
    document, legacy_through, head = row
    if after > head:
        raise ValueError("execution history cursor is beyond the durable head")
    count, maximum = connection.execute(
        """SELECT COUNT(*),COALESCE(MAX(h.sequence),0)
           FROM execution_history_event h
           JOIN execution_event e ON e.sequence=h.execution_sequence AND e.run_id=h.run_id
           WHERE h.run_id=?""",
        (str(run_id),),
    ).fetchone()
    if count != head or maximum != head:
        raise RuntimeStorageUnavailable("execution history has an unresolved sequence gap")
    rows = connection.execute(
        """SELECT h.sequence,e.event_id,e.kind,e.payload,e.result,e.source_time_ns,
                  h.recorded_at_ns,h.authorization_digest,h.authorization_epoch,h.process_generation
           FROM execution_history_event h
           JOIN execution_event e ON e.sequence=h.execution_sequence AND e.run_id=h.run_id
           WHERE h.run_id=? AND h.sequence>? ORDER BY h.sequence LIMIT ?""",
        (str(run_id), after, limit),
    ).fetchall()
    if [row[0] for row in rows] != list(range(after + 1, min(head, after + limit) + 1)):
        raise RuntimeStorageUnavailable("execution history has an unresolved sequence gap")
    return ExecutionHistoryBatch(
        ExecutionHistoryRun.from_json(document),
        legacy_through,
        head,
        tuple(ExecutionHistoryEvent(*row) for row in rows),
    )
