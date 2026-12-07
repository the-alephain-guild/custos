"""Versioned execution history with immutable source provenance."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from custos.core.runtime_authority import RuntimeAuthorityError, RuntimeStorageUnavailable
from custos.core.utc_time import utc_timestamp_key

HistoryOrigin = Literal["offline_unsigned", "operator_permit", "platform_signed"]
_DIGEST = re.compile(r"[0-9a-f]{64}")
HISTORY_INDEX_DDL = {
    "execution_history_run": """CREATE TABLE execution_history_run (
        run_id TEXT PRIMARY KEY REFERENCES execution_run(run_id),
        document TEXT NOT NULL,
        legacy_through INTEGER NOT NULL CHECK(legacy_through>=0),
        head INTEGER NOT NULL CHECK(head>=0)
    )""",
    "execution_history_event": """CREATE TABLE execution_history_event (
        run_id TEXT NOT NULL REFERENCES execution_history_run(run_id),
        sequence INTEGER NOT NULL CHECK(sequence>0),
        execution_sequence INTEGER NOT NULL UNIQUE REFERENCES execution_event(sequence),
        recorded_at_ns INTEGER NOT NULL,
        authorization_digest TEXT NOT NULL,
        authorization_epoch INTEGER NOT NULL CHECK(authorization_epoch>0),
        process_generation INTEGER NOT NULL CHECK(process_generation>0),
        PRIMARY KEY(run_id,sequence)
    )""",
}
HISTORY_PRODUCER_DDL = {
    "execution_run": "CREATE TABLE execution_run (run_id TEXT PRIMARY KEY, identity TEXT NOT NULL)",
    "execution_event": """CREATE TABLE execution_event (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL REFERENCES execution_run(run_id),
        event_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        payload TEXT NOT NULL,
        source_time_ns INTEGER,
        result TEXT NOT NULL,
        UNIQUE(run_id,event_id)
    )""",
    **HISTORY_INDEX_DDL,
    "execution_history_writer": """CREATE TABLE execution_history_writer (
        slot INTEGER PRIMARY KEY CHECK(slot=1),
        generation INTEGER NOT NULL CHECK(generation>=0)
    )""",
}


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
    account_scope: str | None
    connector: str
    strategy_digest: str | None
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
            or not _DIGEST.fullmatch(self.configuration_digest)
            or any(
                self.origin != "offline_unsigned" if value is None else not _DIGEST.fullmatch(value)
                for value in (self.account_scope, self.strategy_digest)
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
    for ddl in HISTORY_INDEX_DDL.values():
        connection.execute(ddl)


def install_history_producer_schema(connection: sqlite3.Connection) -> None:
    for ddl in HISTORY_PRODUCER_DDL.values():
        connection.execute(ddl)
    connection.execute("INSERT INTO execution_history_writer VALUES (1,0)")


def attach_history_writer(connection: sqlite3.Connection) -> int:
    """Allocate the next writer attachment in an initialized producer journal."""
    tables = dict(connection.execute("SELECT name,sql FROM sqlite_master WHERE type='table'"))
    if any(
        " ".join(tables.get(name, "").split()) != " ".join(ddl.split())
        for name, ddl in HISTORY_PRODUCER_DDL.items()
    ):
        raise RuntimeStorageUnavailable("registered execution history producer tables differ")
    row = connection.execute(
        "UPDATE execution_history_writer SET generation=generation+1 WHERE slot=1 "
        "RETURNING generation"
    ).fetchone()
    if row is None:
        raise RuntimeStorageUnavailable("execution history writer generation is missing")
    return int(row[0])


def observed_time_ns(value: str | None) -> int | None:
    if not value:
        return None
    base, nanos = utc_timestamp_key(value)
    instant = datetime.fromisoformat(base).replace(tzinfo=UTC)
    elapsed = instant - datetime(1970, 1, 1, tzinfo=UTC)
    return (elapsed.days * 86400 + elapsed.seconds) * 10**9 + nanos


def append_history_observation(
    connection: sqlite3.Connection,
    *,
    run: ExecutionHistoryRun,
    event_id: str,
    kind: str,
    payload: Mapping[str, object],
    source_time_ns: int | None,
    authorization_digest: str,
    authorization_epoch: int,
    process_generation: int,
) -> None:
    """Append a sanitized producer observation or validate an exact replay."""
    register_history_observer(connection, run)
    document = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), allow_nan=False)
    previous = connection.execute(
        """SELECT e.kind,e.payload,e.source_time_ns,h.authorization_digest,h.authorization_epoch
           FROM execution_event e LEFT JOIN execution_history_event h ON h.execution_sequence=e.sequence
           WHERE e.run_id=? AND e.event_id=?""",
        (str(run.run_id), event_id),
    ).fetchone()
    if previous is not None:
        if tuple(previous) != (
            kind,
            document,
            source_time_ns,
            authorization_digest,
            authorization_epoch,
        ):
            raise RuntimeAuthorityError(
                "execution history observation conflicts with durable bytes"
            )
        return
    sequence = connection.execute(
        """INSERT INTO execution_event(run_id,event_id,kind,payload,source_time_ns,result)
           VALUES (?,?,?,?,?,'observed')""",
        (str(run.run_id), event_id, kind, document, source_time_ns),
    ).lastrowid
    if sequence is None:
        raise RuntimeStorageUnavailable("execution history observation has no source row")
    capture_history_event(
        connection,
        run_id=run.run_id,
        execution_sequence=sequence,
        recorded_at_ns=time.time_ns(),
        authorization_digest=authorization_digest,
        authorization_epoch=authorization_epoch,
        process_generation=process_generation,
    )


def register_history_observer(connection: sqlite3.Connection, run: ExecutionHistoryRun) -> None:
    new_run = (
        connection.execute(
            "INSERT OR IGNORE INTO execution_run VALUES (?,?)",
            (str(run.run_id), run.canonical_json()),
        ).rowcount
        == 1
    )
    bind_history_run(connection, run, initialize=new_run)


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
