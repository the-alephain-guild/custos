"""A reviewed failure retires the same reservation without issuing availability."""

import hashlib
import json
from datetime import timedelta
from uuid import uuid4

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from custos.core import probe_investigation as inv
from custos.core.order_probe_evidence import _canonical, _confirmed_approval, _decode, _time
from custos.core.order_probe_execution import ProbeRefused
from custos.core.probe_resolution import settle_review
from custos.core.utc_time import render_utc
from custos.engines.nautilus import binance_order_probe as adapter
from tests.engines.nautilus.test_binance_order_probe import local as local
from tests.test_managed_account import job as job
from tests.test_managed_probe import managed as managed
from tests.test_order_probe_evidence import APPROVAL, EXPECTED
from tests.test_probe_fence import fence as fence
from tests.test_runner_policy_runtime import POLICY_IDS


def _sign(result, key):
    e = EXPECTED
    subject = f"crucible.order-probe.resolution.v1.{e.tenant_id}.{e.runner_id}.live.{e.approval_id}".encode()
    raw = _canonical(result)
    msg = (
        b"CRUCIBLE-ORDER-PROBE-RESOLUTION-V1\0"
        + len(subject).to_bytes(4, "big")
        + subject
        + len(raw).to_bytes(8, "big")
        + raw
    )
    return {
        "event_bytes": inv._encode(raw),
        "signature_profile": "crucible-order-probe-resolution-v1-exact-bytes",
        "schema_version": 1,
        "event_encoding": "application/json;base64url",
        "signature_key_id": key.key_id,
        "signature": inv._encode(
            Ed25519PrivateKey.from_private_bytes(bytes([0x51]) * 32).sign(msg)
        ),
    }


@pytest.mark.parametrize(
    "failure",
    ["other_attempt", "wrong_digest", "bad_signature", "open_again", "applicant", "pass", "none"],
)
def test_review_release_is_specific_durable_and_never_a_pass(local, monkeypatch, failure):
    worker, venue = local
    v = worker.verifier
    e = EXPECTED
    venue.fail = "resting"
    assert worker.advance() == "review_required"
    venue.fail = ""
    assert worker.advance(allow_new=False) == "review_required"
    assert worker.host.pending(e.approval_id)
    monkeypatch.setattr(inv, "BinanceRestClient", adapter.BinanceRestClient)
    monkeypatch.setattr(inv, "BinanceKeyRestrictionsReader", adapter.BinanceKeyRestrictionsReader)
    monkeypatch.setattr(inv, "venue_proxy_from_environment", lambda _: None)
    doc = _confirmed_approval(APPROVAL, v.control, e)
    expiry = _time(doc["expires_at"])
    venue.env.now = expiry + timedelta(seconds=125)
    request = {
        k: doc[k]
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
    }
    request.update(
        approval_digest=e.approval_digest,
        approval_received=True,
        approval_approved_at=doc["approved_at"],
        approval_expires_at=doc["expires_at"],
        check_not_before=render_utc(expiry + timedelta(seconds=120)),
    )
    state = {}

    def post(path, body, *, correlation_id):
        if path == inv.INQUIRY:
            return {"schema_version": 1, "investigation": request}
        if path == inv.ANSWERS:
            raw = _decode(body["signed_answer"]["event_bytes"])
            answer = json.loads(raw)
            assert answer["outcome"] == "activity_found"
            assert answer["orders_since_approval"][0]["status"] == "canceled"
            state.update(
                {
                    k: request[k]
                    for k in (
                        "tenant_id",
                        "runner_id",
                        "request_id",
                        "approval_id",
                        "approval_digest",
                        "credential_scope_id",
                        "credential_scope_digest",
                        "instrument_id",
                        "venue_account_key",
                        "trading_mode",
                    )
                }
            )
            state.update(
                schema_version=1,
                execution_id=e.execution_id,
                answer_id=answer["answer_id"],
                evidence_digest=hashlib.sha256(raw).hexdigest(),
                queried_at=answer["queried_at"],
                closed_at=render_utc(venue.env.now),
                closed_by=str(uuid4()),
                conclusion="failed_reviewed",
            )
            return {
                "schema_version": 1,
                "answer_id": answer["answer_id"],
                "approval_id": e.approval_id,
                "effect": "evidence_only_confirmed_case",
            }
        assert path.endswith("/resolution")
        signed = _sign(state, v.control)
        if failure == "bad_signature":
            signed["signature"] = inv._encode(bytes(64))
        return {"schema_version": 1, "resolution": signed}

    v.client.post.side_effect = post
    assert inv.investigate(v, worker.clock)
    if failure == "wrong_digest":
        state["evidence_digest"] = "b" * 64
    if failure == "other_attempt":
        state["execution_id"] = str(uuid4())
    if failure == "applicant":
        state["closed_by"] = doc["requested_by"]
    if failure == "pass":
        state["conclusion"] = "passed"
    if failure == "open_again":
        venue.answers["/fapi/v3/account"]["positions"] = [
            {"symbol": "XRPUSDT", "positionSide": "BOTH", "positionAmt": "1"}
        ]
    if failure == "none":
        assert settle_review(v, worker.host, worker.clock)
        assert not settle_review(v, worker.host, worker.clock)
        assert not worker.host.pending(e.approval_id)
        assert worker.advance(allow_new=False) == "idle"
        assert worker.host.risk.store._load_runner_exposure(POLICY_IDS[1]).reserved_notional == 0
    else:
        with pytest.raises((InvalidSignature, ProbeRefused)):
            settle_review(v, worker.host, worker.clock)
        assert worker.host.pending(e.approval_id)
        assert worker.host.risk.store._load_runner_exposure(POLICY_IDS[1]).reserved_notional > 0
    assert v.refresh(now=worker.clock()) == "awaiting_probe"
    assert len(venue.sent) == 1
