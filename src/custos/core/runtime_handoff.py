"""Durable local draining records, before any transfer of execution authority."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import asdict, dataclass
from typing import Literal
from uuid import UUID

from custos.core.runtime_authority import (
    RuntimeAuthorityError,
    RuntimeFence,
    RuntimeFenceStale,
    RuntimeStorageUnavailable,
)


class RuntimeHandoffConflict(RuntimeAuthorityError):
    """A request collides with an already recorded handoff."""


@dataclass(frozen=True)
class RuntimeHandoffRequest:
    transfer_id: UUID
    control_registry_id: UUID
    account_scope: str
    source_run_id: UUID
    source_control: Literal["local", "platform"]
    source_epoch: int
    target_run_id: UUID
    target_control: Literal["local", "platform"]
    target_descriptor_sha256: str
    schema_version: int = 1

    def __post_init__(self) -> None:
        for identifier in (
            self.transfer_id,
            self.control_registry_id,
            self.source_run_id,
            self.target_run_id,
        ):
            if not isinstance(identifier, UUID) or identifier.version != 4:
                raise RuntimeAuthorityError("handoff requires UUIDv4 identities")
        if (
            type(self.schema_version) is not int
            or self.schema_version != 1
            or self.source_run_id == self.target_run_id
            or self.source_control not in ("local", "platform")
            or self.target_control not in ("local", "platform")
            or self.source_control == self.target_control
            or type(self.source_epoch) is not int
            or not 0 < self.source_epoch < 2**63 - 1
        ):
            raise RuntimeAuthorityError("handoff source or target is invalid")
        for digest in (self.account_scope, self.target_descriptor_sha256):
            if type(digest) is not str or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
                raise RuntimeAuthorityError("handoff requires exact SHA-256 identities")

    def canonical_payload(self) -> str:
        return json.dumps(asdict(self), default=str, sort_keys=True, separators=(",", ":"))

    def require_source(self, registry_id: UUID, fence: RuntimeFence) -> None:
        if (
            self.control_registry_id != registry_id
            or self.account_scope != fence.account_scope
            or self.source_run_id != fence.run_id
            or self.source_control != fence.control_source
            or self.source_epoch != fence.authorization_epoch
        ):
            raise RuntimeFenceStale("handoff request does not name the current source")


def parse_handoff_request(payload: str) -> RuntimeHandoffRequest:
    data = json.loads(payload)
    for key in ("transfer_id", "control_registry_id", "source_run_id", "target_run_id"):
        data[key] = UUID(data[key])
    request = RuntimeHandoffRequest(**data)
    if request.canonical_payload() != payload:
        raise ValueError("handoff payload is not canonical")
    return request


def handoff_schema_version(connection: sqlite3.Connection) -> int:
    return int(connection.execute("SELECT schema_version FROM registry_meta").fetchone()[0])


def read_drain(connection: sqlite3.Connection, scope: str) -> RuntimeHandoffRequest | None:
    if handoff_schema_version(connection) == 1:
        return None
    row = connection.execute(
        "SELECT transfer_id,payload,payload_sha256 FROM runtime_handoff WHERE scope=?", (scope,)
    ).fetchone()
    if row is None:
        return None
    try:
        payload = row["payload"]
        if type(payload) is not str or not 0 < len(payload) <= 4096:
            raise ValueError("handoff record payload is invalid")
        request = parse_handoff_request(payload)
        if (
            request.account_scope != scope
            or str(request.transfer_id) != row["transfer_id"]
            or hashlib.sha256(payload.encode()).hexdigest() != row["payload_sha256"]
        ):
            raise ValueError("handoff record identity differs")
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise RuntimeStorageUnavailable("handoff record evidence is unavailable") from error
    return request


def require_unused_transfer_id(connection: sqlite3.Connection, transfer_id: UUID) -> None:
    if (
        handoff_schema_version(connection) >= 2
        and connection.execute(
            "SELECT 1 FROM runtime_handoff WHERE transfer_id=?", (str(transfer_id),)
        ).fetchone()
        is not None
    ):
        raise RuntimeHandoffConflict("handoff transfer ID is already recorded for another account")
    if (
        handoff_schema_version(connection) >= 7
        and connection.execute(
            "SELECT 1 FROM runtime_platform_returns WHERE original_transfer_id=? OR return_transfer_id=?",
            (str(transfer_id), str(transfer_id)),
        ).fetchone()
        is not None
    ):
        raise RuntimeHandoffConflict("handoff transfer ID is already archived")


def _upgrade_registry(connection: sqlite3.Connection, target: Literal[2, 3, 4, 5, 6, 7]) -> None:
    previous = handoff_schema_version(connection)
    if previous >= target:
        return
    # Each DDL statement remains in the original write transaction.
    if previous == 1:
        connection.execute(
            "CREATE TABLE runtime_handoff (scope TEXT PRIMARY KEY, transfer_id TEXT NOT NULL UNIQUE,"
            " payload TEXT NOT NULL, payload_sha256 TEXT NOT NULL)"
        )
    if previous < 3 <= target:
        connection.execute(
            "CREATE TABLE runtime_source_sessions (scope TEXT NOT NULL,run_id TEXT NOT NULL,"
            " authorization_epoch INTEGER NOT NULL,process_generation INTEGER NOT NULL,"
            " initial_generation INTEGER,witness TEXT NOT NULL,witness_sha256 TEXT NOT NULL,"
            " PRIMARY KEY(scope,run_id,process_generation))"
        )
    if previous < 4 <= target:
        connection.execute(
            "CREATE TABLE runtime_handoff_stop (scope TEXT PRIMARY KEY,transfer_id TEXT NOT NULL UNIQUE,"
            " process_generation INTEGER NOT NULL,witness TEXT NOT NULL,witness_sha256 TEXT NOT NULL)"
        )
    if previous < 5 <= target:
        connection.execute(
            "CREATE TABLE runtime_handoff_flat (scope TEXT PRIMARY KEY,transfer_id TEXT NOT NULL UNIQUE,"
            " process_generation INTEGER NOT NULL,source_sha256 TEXT NOT NULL,"
            " witness TEXT NOT NULL,witness_sha256 TEXT NOT NULL)"
        )
    if previous < 6 <= target:
        connection.execute(
            "CREATE TABLE runtime_handoff_commit (scope TEXT PRIMARY KEY, transfer_id TEXT NOT NULL UNIQUE,"
            " receipt TEXT NOT NULL, receipt_sha256 TEXT NOT NULL)"
        )
    if previous < 7 <= target:
        connection.execute(
            "CREATE TABLE runtime_platform_returns (scope TEXT NOT NULL,"
            " target_epoch INTEGER NOT NULL, original_transfer_id TEXT NOT NULL UNIQUE,"
            " return_transfer_id TEXT NOT NULL UNIQUE, receipt TEXT NOT NULL,"
            " receipt_sha256 TEXT NOT NULL, outbound_archive TEXT NOT NULL,"
            " outbound_archive_sha256 TEXT NOT NULL, PRIMARY KEY(scope,target_epoch))"
        )
        for operation in ("UPDATE", "DELETE"):
            connection.execute(
                f"CREATE TRIGGER platform_return_no_{operation.lower()} BEFORE {operation}"
                " ON runtime_platform_returns BEGIN"
                " SELECT RAISE(ABORT,'platform return history is immutable'); END"
            )
        connection.execute(
            """
            CREATE TABLE account_authority_upgrade (
                scope TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                control_source TEXT NOT NULL CHECK(control_source IN ('local','platform')),
                permit_digest TEXT NOT NULL,
                authorization_epoch INTEGER NOT NULL,
                process_generation INTEGER NOT NULL,
                owner_id TEXT,
                phase TEXT NOT NULL CHECK(phase IN ('recovery_required','retired','return_pending')),
                stores TEXT NOT NULL,
                lock_device TEXT NOT NULL,
                lock_inode TEXT NOT NULL
            )
            """
        )
        connection.execute("INSERT INTO account_authority_upgrade SELECT * FROM account_authority")
        connection.execute("DROP TABLE account_authority")
        connection.execute("ALTER TABLE account_authority_upgrade RENAME TO account_authority")
    connection.execute(
        f"CREATE TABLE registry_meta_upgrade (schema_version INTEGER NOT NULL "
        f"CHECK(schema_version={target}), registry_id TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO registry_meta_upgrade SELECT ?,registry_id FROM registry_meta", (target,)
    )
    connection.execute("DROP TABLE registry_meta")
    connection.execute("ALTER TABLE registry_meta_upgrade RENAME TO registry_meta")


def persist_drain(connection: sqlite3.Connection, request: RuntimeHandoffRequest) -> None:
    """Create the drain interlock in the existing write transaction."""
    _upgrade_registry(connection, 2)
    payload = request.canonical_payload()
    connection.execute(
        "INSERT INTO runtime_handoff VALUES (?,?,?,?)",
        (
            request.account_scope,
            str(request.transfer_id),
            payload,
            hashlib.sha256(payload.encode()).hexdigest(),
        ),
    )


@dataclass(frozen=True)
class SourceSessionWitness:
    session_address: str
    journal_id: UUID
    checkpoint_revision: int
    account_snapshot_keccak256: str
    source_block: int
    source_timestamp: int

    def __post_init__(self) -> None:
        if (
            type(self.session_address) is not str
            or re.fullmatch(r"0x[0-9a-f]{40}", self.session_address) is None
            or self.session_address == "0x" + "0" * 40
            or not isinstance(self.journal_id, UUID)
            or type(self.account_snapshot_keccak256) is not str
            or re.fullmatch(r"0x[0-9a-f]{64}", self.account_snapshot_keccak256) is None
            or not all(
                type(value) is int and 0 < value < 2**64
                for value in (self.checkpoint_revision, self.source_block, self.source_timestamp)
            )
        ):
            raise RuntimeAuthorityError("source session witness is invalid")

    def canonical_payload(self) -> str:
        return json.dumps(asdict(self), default=str, sort_keys=True, separators=(",", ":"))


def _parse_session_witness(payload: str) -> SourceSessionWitness:
    if type(payload) is not str or not 0 < len(payload) <= 4096:
        raise ValueError("source session payload is invalid")
    fields = json.loads(payload)
    fields["journal_id"] = UUID(fields["journal_id"])
    witness = SourceSessionWitness(**fields)
    if witness.canonical_payload() != payload:
        raise ValueError("source session payload is not canonical")
    return witness


def _source_session_digest(*values: object) -> str:
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def persist_source_session(
    connection: sqlite3.Connection,
    fence: RuntimeFence,
    witness: SourceSessionWitness,
    *,
    new_authorization: bool,
) -> None:
    _upgrade_registry(connection, 3)
    owner = (fence.account_scope, str(fence.run_id), fence.authorization_epoch)
    generation = fence.process_generation
    earliest = connection.execute(
        "SELECT initial_generation FROM runtime_source_sessions WHERE scope=? AND run_id=?"
        " AND authorization_epoch=? ORDER BY process_generation LIMIT 1",
        owner,
    ).fetchone()
    initial_generation = (
        generation if new_authorization else earliest["initial_generation"] if earliest else None
    )
    payload = witness.canonical_payload()
    values = (*owner, generation, initial_generation, payload)
    previous = connection.execute(
        "SELECT * FROM runtime_source_sessions WHERE scope=? AND run_id=? AND process_generation=?",
        (*owner[:2], generation),
    ).fetchone()
    record = (*values, _source_session_digest(*values))
    if previous is not None:
        if tuple(previous) != record:
            raise RuntimeAuthorityError("source session conflicts with this process generation")
        return
    connection.execute("INSERT INTO runtime_source_sessions VALUES (?,?,?,?,?,?,?)", record)


def read_source_sessions(
    connection: sqlite3.Connection, request: RuntimeHandoffRequest, registration: sqlite3.Row
) -> tuple[SourceSessionWitness, ...]:
    if handoff_schema_version(connection) < 3:
        raise RuntimeStorageUnavailable("source session history is incomplete")
    owner = (request.account_scope, str(request.source_run_id), request.source_epoch)
    rows = connection.execute(
        "SELECT * FROM runtime_source_sessions WHERE scope=? AND run_id=? AND authorization_epoch=?"
        " ORDER BY process_generation",
        owner,
    ).fetchall()
    initial = rows[0]["initial_generation"] if rows else None
    final = registration["process_generation"]
    if type(initial) is not int or not 0 < initial <= final or len(rows) != final - initial + 1:
        raise RuntimeStorageUnavailable("source session history is incomplete")
    witnesses = []
    try:
        journal = json.loads(registration["stores"])["journal"]
        for generation, row in enumerate(rows, initial):
            payload = row["witness"]
            if (
                row["process_generation"] != generation
                or row["initial_generation"] != initial
                or type(payload) is not str
                or not 0 < len(payload) <= 4096
                or row["witness_sha256"]
                != _source_session_digest(*owner, generation, initial, payload)
            ):
                raise ValueError("source session record differs")
            witness = _parse_session_witness(payload)
            if (
                str(witness.journal_id) != journal["store_id"]
                or witness.checkpoint_revision > journal["sequence"]
            ):
                raise ValueError("source session witness differs from its original journal")
            witnesses.append(witness)
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise RuntimeStorageUnavailable("source session history is incomplete") from error
    return tuple(witnesses)


@dataclass(frozen=True)
class SourceStopWitness:
    checkpoint: SourceSessionWitness
    trading_covered_block: int

    def __post_init__(self) -> None:
        if (
            type(self.checkpoint) is not SourceSessionWitness
            or type(self.trading_covered_block) is not int
            or not self.checkpoint.source_block <= self.trading_covered_block < 2**64
        ):
            raise RuntimeAuthorityError("source stop lacks complete trading coverage")

    def canonical_payload(self) -> str:
        return json.dumps(asdict(self), default=str, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class HandoffSourceEvidence:
    request: RuntimeHandoffRequest
    stop: SourceStopWitness
    sessions: tuple[SourceSessionWitness, ...]
    permit_digest: str


def _stop_is_after_session(stop: SourceStopWitness, selected: SourceSessionWitness) -> bool:
    current = stop.checkpoint
    return (
        current.session_address == selected.session_address
        and current.journal_id == selected.journal_id
        and current.checkpoint_revision >= selected.checkpoint_revision
        and current.source_block >= selected.source_block
        and current.source_timestamp >= selected.source_timestamp
    )


def persist_source_stop(
    connection: sqlite3.Connection,
    request: RuntimeHandoffRequest,
    registration: sqlite3.Row,
    stop: SourceStopWitness,
) -> None:
    # A stop can be retained even when an earlier generation lacks a session witness.
    scope = request.account_scope
    generation = registration["process_generation"]
    owner = (scope, str(request.source_run_id), request.source_epoch, generation)
    if handoff_schema_version(connection) < 3:
        raise RuntimeStorageUnavailable("source stop has no selected session evidence")
    selected = connection.execute(
        "SELECT * FROM runtime_source_sessions WHERE scope=? AND run_id=?"
        " AND authorization_epoch=? AND process_generation=?",
        owner,
    ).fetchone()
    if selected is None:
        raise RuntimeStorageUnavailable("source stop has no selected session evidence")
    payload = selected["witness"]
    try:
        if selected["witness_sha256"] != _source_session_digest(
            *owner, selected["initial_generation"], payload
        ):
            raise ValueError("selected session digest differs")
        witness = _parse_session_witness(payload)
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise RuntimeStorageUnavailable("selected session evidence is unavailable") from error
    if not _stop_is_after_session(stop, witness):
        raise RuntimeAuthorityError("source stop differs from its selected session")
    _upgrade_registry(connection, 4)
    record = (scope, str(request.transfer_id), generation, stop.canonical_payload())
    connection.execute(
        "INSERT INTO runtime_handoff_stop VALUES (?,?,?,?,?)",
        (*record, _source_session_digest(*record)),
    )


def read_source_stop(
    connection: sqlite3.Connection,
    request: RuntimeHandoffRequest,
    registration: sqlite3.Row,
    sessions: tuple[SourceSessionWitness, ...],
) -> SourceStopWitness:
    if handoff_schema_version(connection) < 4:
        raise RuntimeStorageUnavailable("source stop witness is missing")
    row = connection.execute(
        "SELECT * FROM runtime_handoff_stop WHERE scope=?", (request.account_scope,)
    ).fetchone()
    if row is None:
        raise RuntimeStorageUnavailable("source stop witness is missing")
    try:
        payload = row["witness"]
        transfer = str(request.transfer_id)
        generation = registration["process_generation"]
        if (
            row["transfer_id"] != transfer
            or row["process_generation"] != generation
            or type(payload) is not str
            or not 0 < len(payload) <= 4096
            or row["witness_sha256"]
            != _source_session_digest(request.account_scope, transfer, generation, payload)
        ):
            raise ValueError("source stop record differs")
        fields = json.loads(payload)
        checkpoint = fields["checkpoint"]
        checkpoint["journal_id"] = UUID(checkpoint["journal_id"])
        fields["checkpoint"] = SourceSessionWitness(**checkpoint)
        stop = SourceStopWitness(**fields)
        journal = json.loads(registration["stores"])["journal"]
        if (
            stop.canonical_payload() != payload
            or not _stop_is_after_session(stop, sessions[-1])
            or stop.checkpoint.checkpoint_revision > journal["sequence"]
        ):
            raise ValueError("source stop witness differs")
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise RuntimeStorageUnavailable("source stop witness is unavailable") from error
    return stop
