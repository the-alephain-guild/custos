"""The single, durable ownership transition from a retired local run."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import asdict, dataclass
from uuid import UUID

from custos.core.runtime_authority import RuntimeAuthorityError, RuntimeStorageUnavailable
from custos.core.runtime_handoff import (
    RuntimeHandoffRequest,
    _upgrade_registry,
    handoff_schema_version,
)
from custos.core.runtime_handoff_flat import HandoffFlatWitness


@dataclass(frozen=True)
class HandoffPreparedIdentity:
    tenant_id: str
    target_runner_id: UUID
    promotion_id: UUID
    deployment_spec_id: UUID
    deployment_spec_sha256: str
    review_sha256: str
    source_boundary_sha256: str
    prepared_receipt_sha256: str
    issued_at_unix: int
    expires_at_unix: int

    def __post_init__(self) -> None:
        if (
            type(self.tenant_id) is not str
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.tenant_id)
            or not all(
                isinstance(value, UUID) and value.int != 0
                for value in (self.target_runner_id, self.promotion_id, self.deployment_spec_id)
            )
            or not all(
                type(digest) is str and re.fullmatch(r"[0-9a-f]{64}", digest)
                for digest in (
                    self.deployment_spec_sha256,
                    self.review_sha256,
                    self.source_boundary_sha256,
                    self.prepared_receipt_sha256,
                )
            )
            or type(self.issued_at_unix) is not int
            or type(self.expires_at_unix) is not int
            or not 0 < self.issued_at_unix < self.expires_at_unix < 2**63
            or self.expires_at_unix - self.issued_at_unix > 120
        ):
            raise RuntimeAuthorityError("prepared handoff identity is invalid")

    def require_current(self, now: float) -> None:
        if not self.issued_at_unix <= now < self.expires_at_unix:
            raise RuntimeAuthorityError("prepared handoff receipt expired before ownership commit")


@dataclass(frozen=True)
class HandoffCommitReceipt:
    request: RuntimeHandoffRequest
    source_process_generation: int
    source_registration_sha256: str
    target_authorization_epoch: int
    prepared: HandoffPreparedIdentity
    flat: HandoffFlatWitness
    committed_at_unix: int
    schema_version: int = 1

    def __post_init__(self) -> None:
        if (
            type(self.schema_version) is not int
            or self.schema_version != 1
            or self.request.source_control != "local"
            or self.request.target_control != "platform"
            or type(self.source_process_generation) is not int
            or not 0 < self.source_process_generation < 2**63
            or type(self.source_registration_sha256) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", self.source_registration_sha256)
            or type(self.target_authorization_epoch) is not int
            or self.target_authorization_epoch != self.request.source_epoch + 1
            or type(self.committed_at_unix) is not int
        ):
            raise RuntimeAuthorityError("handoff ownership commit identity is invalid")
        self.prepared.require_current(self.committed_at_unix)

    def canonical_payload(self) -> str:
        return json.dumps(asdict(self), default=str, sort_keys=True, separators=(",", ":"))


def read_handoff_commit(connection: sqlite3.Connection, scope: str) -> HandoffCommitReceipt | None:
    if handoff_schema_version(connection) < 6:
        return None
    row = connection.execute(
        "SELECT transfer_id,receipt,receipt_sha256 FROM runtime_handoff_commit WHERE scope=?",
        (scope,),
    ).fetchone()
    if row is None:
        return None
    try:
        raw = row["receipt"]
        if type(raw) is not str or not 0 < len(raw) <= 8192:
            raise ValueError("ownership receipt size differs")
        data = json.loads(raw)
        request = data["request"]
        for field in ("transfer_id", "control_registry_id", "source_run_id", "target_run_id"):
            request[field] = UUID(request[field])
        data["request"] = RuntimeHandoffRequest(**request)
        prepared = data["prepared"]
        for field in ("target_runner_id", "promotion_id", "deployment_spec_id"):
            prepared[field] = UUID(prepared[field])
        data["prepared"] = HandoffPreparedIdentity(**prepared)
        data["flat"] = HandoffFlatWitness(**data["flat"])
        receipt = HandoffCommitReceipt(**data)
        if (
            receipt.request.account_scope != scope
            or str(receipt.request.transfer_id) != row["transfer_id"]
            or receipt.canonical_payload() != raw
            or hashlib.sha256(raw.encode()).hexdigest() != row["receipt_sha256"]
        ):
            raise ValueError("ownership receipt binding differs")
    except (ValueError, KeyError, TypeError, AttributeError, RuntimeAuthorityError) as error:
        raise RuntimeStorageUnavailable("handoff ownership receipt is unavailable") from error
    return receipt


def persist_handoff_commit(connection: sqlite3.Connection, receipt: HandoffCommitReceipt) -> None:
    _upgrade_registry(connection, 6)
    payload = receipt.canonical_payload()
    connection.execute(
        "INSERT INTO runtime_handoff_commit VALUES (?,?,?,?)",
        (
            receipt.request.account_scope,
            str(receipt.request.transfer_id),
            payload,
            hashlib.sha256(payload.encode()).hexdigest(),
        ),
    )
