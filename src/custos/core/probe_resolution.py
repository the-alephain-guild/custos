"""Retire a disputed hold only after matching an independently signed negative closure."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from custos.core.account_verification import AccountVerifier, _db
from custos.core.order_probe_evidence import (
    ConfirmedProbe,
    _canonical,
    _confirmed_approval,
    _decode,
    _time,
    _uuid,
)
from custos.core.order_probe_execution import Execution, ProbeRefused
from custos.core.probe_investigation import _reading
from custos.engines.nautilus.binance_order_probe import BinanceProbeHost


def _require(condition: bool) -> None:
    if not condition:
        raise ProbeRefused("probe resolution not independently confirmed")


def _verify(
    job: Execution, approval: dict[str, Any], envelope: dict[str, Any], observation: bytes
) -> dict[str, Any]:
    v = job.authority
    e = job.expected
    v.require_identity(e, job._now())
    a = _confirmed_approval(approval, v.control, e)
    _require(
        set(envelope)
        == {
            "schema_version",
            "event_encoding",
            "event_bytes",
            "signature",
            "signature_profile",
            "signature_key_id",
        }
        and type(envelope["schema_version"]) is int
        and envelope["schema_version"] == 1
        and envelope["signature_key_id"] == v.control.key_id
        and envelope["signature_profile"] == "crucible-order-probe-resolution-v1-exact-bytes"
        and envelope["event_encoding"] == "application/json;base64url"
    )
    raw = _decode(envelope["event_bytes"])
    subject = f"crucible.order-probe.resolution.v1.{e.tenant_id}.{e.runner_id}.live.{e.approval_id}".encode()
    frame = (
        b"CRUCIBLE-ORDER-PROBE-RESOLUTION-V1\0"
        + len(subject).to_bytes(4, "big")
        + subject
        + len(raw).to_bytes(8, "big")
        + raw
    )
    Ed25519PublicKey.from_public_bytes(v.control.public_key).verify(
        _decode(envelope["signature"]), frame
    )
    result = json.loads(raw)
    _require(
        raw == _canonical(result)
        and result["schema_version"] == 1
        and all(
            result[k] == a[k]
            for k in (
                "tenant_id",
                "runner_id",
                "request_id",
                "approval_id",
                "credential_scope_id",
                "credential_scope_digest",
                "venue_account_key",
                "instrument_id",
                "trading_mode",
            )
        )
        and result["execution_id"] == e.execution_id
        and result["approval_digest"] == e.approval_digest
        and result["conclusion"] in ("failed_reviewed", "not_booked", "expired_unexecuted")
    )
    if result["conclusion"] == "expired_unexecuted":
        _require(result["closed_by"] is None)
    else:
        _require(_uuid(result["closed_by"]) != a["requested_by"])
    stored = json.loads(observation)["signed_answer"]
    payload = _decode(stored["event_bytes"])
    answer = json.loads(payload)
    _require(
        stored["signature_key_id"] == v.registered.key.key_id
        and hashlib.sha256(payload).hexdigest() == result["evidence_digest"]
        and answer["answer_id"] == result["answer_id"]
        and answer["approval_id"] == e.approval_id
        and answer["queried_at"] == result["queried_at"]
        and answer["outcome"] in ("clear", "activity_found")
        and not answer["open_orders"]
        and answer["position_quantity"] == "0"
        and _time(a["expires_at"]) + timedelta(seconds=120)
        < _time(answer["queried_at"])
        <= _time(result["closed_at"])
        <= job._now()
    )
    return result


def settle_review(
    v: AccountVerifier, host: BinanceProbeHost, clock: Callable[[], datetime]
) -> bool:
    """Check for an owner decision only when this journal produced the account reading."""
    if not v.database.exists() or v.database.is_symlink():
        return False
    with closing(_db(v.database)) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"order_probe_execution", "probe_answer_history"}.issubset(tables):
            return False
        migrated = any(
            r[1] == "reviewed" for r in db.execute("PRAGMA table_info(order_probe_execution)")
        )
        rows = db.execute(
            "SELECT e.binding,e.approval FROM order_probe_execution e "
            "WHERE e.closed IS NULL AND EXISTS(SELECT 1 FROM probe_answer_history h WHERE h.approval=e.approval_id) "
            + ("AND e.reviewed IS NULL " if migrated else "")
            + "ORDER BY e.rowid"
        ).fetchall()
    if not rows:
        return False
    binding, approval = rows[0]
    expected = ConfirmedProbe(**json.loads(binding))
    job = Execution(expected, v, clock)
    v.require_identity(expected, clock())
    reply = v.client.post(
        "/api/v1/runner-order-probes/resolution",
        {
            "schema_version": 1,
            "approval_id": expected.approval_id,
            "credential_scope_id": expected.credential_scope_id,
            "credential_scope_digest": expected.credential_scope_digest,
        },
        correlation_id=uuid4(),
    )
    _require(reply["schema_version"] == 1)
    signed = reply["resolution"]
    if signed is None:
        return False
    answer_id = _uuid(json.loads(_decode(signed["event_bytes"]))["answer_id"])
    with job._exclusive():
        with job._write() as db:
            row = job._record(db)
            _require(row["closed"] is None)
            history = db.execute(
                "SELECT body FROM probe_answer_history WHERE approval=? AND answer=?",
                (expected.approval_id, answer_id),
            ).fetchone()
            _require(history is not None)
            result = _verify(job, json.loads(approval), signed, history[0])
            if row["attempt"] is not None:
                _require(result["conclusion"] != "expired_unexecuted")
            if row["stopped"] is not None:
                _require(
                    _time(json.loads(row["stopped"])["stopped_at"]) < _time(result["queried_at"])
                )
    credential = v.vault.decrypt(expected.credential_scope_id)
    _require(
        credential.get("scope_digest") == expected.credential_scope_digest
        and credential.get("permission_scope") == "trade_no_withdraw"
    )
    doc = _confirmed_approval(json.loads(approval), v.control, expected)
    check = _reading(
        credential,
        {
            "approval_approved_at": doc["approved_at"],
            "venue_account_key": doc["venue_account_key"],
        },
        v.symbol,
        clock,
    )
    _require(
        check["position_quantity"] == "0"
        and not check["open_orders"]
        and all(
            r["status"] in ("canceled", "rejected", "expired", "filled")
            for r in check["orders_since_approval"]
        )
    )
    with job._exclusive():
        with job._write() as db:
            latest = job._record(db)
            _require(latest["stopped"] == row["stopped"] and latest["closed"] is None)
            pending = db.execute(
                "SELECT review_notice FROM order_probe_observations WHERE approval_id=?",
                (expected.approval_id,),
            ).fetchone()
            if pending and pending[0]:
                _require(_time(json.loads(pending[0])["stopped_at"]) < _time(result["queried_at"]))
        if host.pending(expected.approval_id):
            _require(host.risk is not None)
            with host.fence.claim(expected) as lease:
                lease.finish_review(result, host.risk.release)
        # If the process died after the host commit, this idempotent readback
        # can still retire its original row. Never populate current_probe here.
        with job._write() as db:
            row = job._record(db)
            _require(row["closed"] is None)
            db.execute(
                "UPDATE order_probe_execution SET reviewed=? WHERE approval_id=?",
                (_canonical(signed), expected.approval_id),
            )
        return True
