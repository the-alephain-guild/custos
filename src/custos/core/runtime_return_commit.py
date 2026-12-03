"""Retain each platform return and the outbound history superseded by it."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import asdict, dataclass
from uuid import UUID

from custos.core.platform_papertrade_stop import PlatformPapertradeStopWitness
from custos.core.platform_process_identity import PlatformFenceError
from custos.core.runtime_authority import RuntimeStorageUnavailable
from custos.core.runtime_handoff import _upgrade_registry, handoff_schema_version
from custos.core.runtime_handoff_flat import HandoffFlatWitness
from custos.local.platform_return_authorization import PlatformReturnDocumentV1

_OUTBOUND_TABLES = (
    "runtime_handoff",
    "runtime_handoff_stop",
    "runtime_handoff_flat",
    "runtime_handoff_commit",
)


def _canonical(data: dict) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def _digest(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True)
class PlatformReturnCommitReceipt:
    authorization: PlatformReturnDocumentV1
    authorization_sha256: str
    source: PlatformPapertradeStopWitness
    flat: HandoffFlatWitness
    committed_at_unix: int

    def __post_init__(self) -> None:
        doc = self.authorization
        source = self.source
        if (
            type(self.authorization_sha256) is not str
            or re.fullmatch(r"[0-9a-f]{64}", self.authorization_sha256) is None
            or doc.account_scope != source.account_scope
            or doc.source.deployment_instance_id != source.deployment_instance_id
            or doc.source.handoff_commit_sha256 != source.handoff_commit_sha256
            or doc.source.stop_witness_sha256
            != hashlib.sha256(source.canonical_document()).hexdigest()
            or doc.target.authorization_epoch != doc.source.authorization_epoch + 1
            or type(self.committed_at_unix) is not int
            or not source.stopped_at_unix
            <= doc.issued_at_unix
            <= self.committed_at_unix
            < doc.expires_at_unix
            or not 0 < doc.expires_at_unix - doc.issued_at_unix <= 120
            or self.flat.finalized_timestamp < source.stopped_at_unix
        ):
            raise RuntimeStorageUnavailable("platform return receipt evidence differs")
        self.flat.require_stop(source.flat)

    def canonical_payload(self) -> str:
        return _canonical(
            {
                "authorization": self.authorization.model_dump(mode="json"),
                "authorization_sha256": self.authorization_sha256,
                "source": json.loads(self.source.canonical_document()),
                "flat": asdict(self.flat),
                "committed_at_unix": self.committed_at_unix,
            }
        )


def read_platform_return(
    connection: sqlite3.Connection,
    scope: str,
    *,
    transfer_id: UUID | None = None,
    epoch: int | None = None,
) -> PlatformReturnCommitReceipt | None:
    if handoff_schema_version(connection) < 7:
        return None
    if transfer_id is not None:
        row = connection.execute(
            "SELECT * FROM runtime_platform_returns WHERE scope=? AND return_transfer_id=?",
            (scope, str(transfer_id)),
        ).fetchone()
    else:
        row = connection.execute(
            "SELECT * FROM runtime_platform_returns WHERE scope=? AND target_epoch=?",
            (scope, epoch),
        ).fetchone()
    if row is None:
        return None
    try:
        raw = row["receipt"]
        archive_raw = row["outbound_archive"]
        if (
            type(raw) is not str
            or not 0 < len(raw) <= 8192
            or _digest(raw) != row["receipt_sha256"]
            or type(archive_raw) is not str
            or not 0 < len(archive_raw) <= 32768
            or _digest(archive_raw) != row["outbound_archive_sha256"]
        ):
            raise ValueError("retained platform return digest differs")
        archive = json.loads(archive_raw)
        data = json.loads(raw)
        doc = PlatformReturnDocumentV1.model_validate(data["authorization"])
        witness = PlatformPapertradeStopWitness.from_retained(
            _canonical(data["source"]).encode(), doc.source.stop_witness_sha256
        )
        receipt = PlatformReturnCommitReceipt(
            doc,
            data["authorization_sha256"],
            witness,
            HandoffFlatWitness(**data["flat"]),
            data["committed_at_unix"],
        )
        original = archive["runtime_handoff_commit"]
        if (
            receipt.canonical_payload() != raw
            or doc.account_scope != scope
            or str(doc.return_transfer_id) != row["return_transfer_id"]
            or doc.target.authorization_epoch != row["target_epoch"]
            or original["scope"] != scope
            or original["transfer_id"] != row["original_transfer_id"]
            or _digest(original["receipt"]) != doc.source.handoff_commit_sha256
        ):
            raise ValueError("retained platform return identity differs")
        return receipt
    except (ValueError, TypeError, KeyError, PlatformFenceError) as error:
        raise RuntimeStorageUnavailable("platform return receipt is unavailable") from error


def archive_outbound_handoff(
    connection: sqlite3.Connection,
    active: sqlite3.Row,
    receipt: PlatformReturnCommitReceipt,
    original_transfer_id: UUID,
) -> None:
    """Move the original handoff off the active account path in the ownership transaction."""
    _upgrade_registry(connection, 7)
    doc = receipt.authorization
    scope = doc.account_scope
    archive = {"account_authority": dict(active)}
    for table in _OUTBOUND_TABLES:
        row = connection.execute(f"SELECT * FROM {table} WHERE scope=?", (scope,)).fetchone()
        if row is None or row["transfer_id"] != str(original_transfer_id):
            raise RuntimeStorageUnavailable("platform return source history changed")
        archive[table] = dict(row)

    raw = receipt.canonical_payload()
    archive_raw = _canonical(archive)
    connection.execute(
        "INSERT INTO runtime_platform_returns VALUES (?,?,?,?,?,?,?,?)",
        (
            scope,
            doc.target.authorization_epoch,
            str(original_transfer_id),
            str(doc.return_transfer_id),
            raw,
            _digest(raw),
            archive_raw,
            _digest(archive_raw),
        ),
    )
    for table in _OUTBOUND_TABLES:
        connection.execute(f"DELETE FROM {table} WHERE scope=?", (scope,))


def require_fresh_return_stores(
    connection: sqlite3.Connection, receipt: PlatformReturnCommitReceipt, observed: str
) -> None:
    doc = receipt.authorization
    row = connection.execute(
        "SELECT outbound_archive FROM runtime_platform_returns WHERE scope=? AND target_epoch=?",
        (doc.account_scope, doc.target.authorization_epoch),
    ).fetchone()
    if row is None:
        raise RuntimeStorageUnavailable("platform return has no archived stores")
    try:
        archive = json.loads(row["outbound_archive"])
        prior = json.loads(archive["account_authority"]["stores"])
        current = json.loads(observed)
        prior_paths = {entry["path"] for entry in prior.values()}
        prior_ids = {entry["store_id"] for entry in prior.values()}
        prior_ids.update(
            (str(receipt.source.store_id), str(receipt.source.flat.checkpoint.journal_id))
        )
        reuses_archived_store = any(
            entry["path"] in prior_paths or entry["store_id"] in prior_ids
            for entry in current.values()
        )
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise RuntimeStorageUnavailable(
            "platform return archived stores are unavailable"
        ) from error
    if reuses_archived_store:
        raise RuntimeStorageUnavailable("returned run cannot reuse its archived stores")
