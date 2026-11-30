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
        handoff_schema_version(connection) == 2
        and connection.execute(
            "SELECT 1 FROM runtime_handoff WHERE transfer_id=?", (str(transfer_id),)
        ).fetchone()
        is not None
    ):
        raise RuntimeHandoffConflict("handoff transfer ID is already recorded for another account")


def persist_drain(connection: sqlite3.Connection, request: RuntimeHandoffRequest) -> None:
    """Create the v2 interlock and first drain in the existing write transaction."""
    if handoff_schema_version(connection) == 1:
        # Do not use executescript: it commits the surrounding transaction.
        connection.execute(
            "CREATE TABLE runtime_handoff (scope TEXT PRIMARY KEY, transfer_id TEXT NOT NULL UNIQUE,"
            " payload TEXT NOT NULL, payload_sha256 TEXT NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE registry_meta_v2 ("
            "schema_version INTEGER NOT NULL CHECK(schema_version=2), registry_id TEXT NOT NULL)"
        )
        connection.execute("INSERT INTO registry_meta_v2 SELECT 2,registry_id FROM registry_meta")
        connection.execute("DROP TABLE registry_meta")
        connection.execute("ALTER TABLE registry_meta_v2 RENAME TO registry_meta")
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
