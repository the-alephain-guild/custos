"""Read-only expiry investigation, including retries with an old signed response."""

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from custos.core import probe_investigation as inv
from custos.core.order_probe_evidence import _canonical, _decode, _verified
from custos.core.order_probe_execution import ProbeRefused
from custos.core.utc_time import render_utc
from tests.engines.nautilus.test_binance_account_reader import order
from tests.engines.nautilus.test_binance_key_restrictions import _accepted
from tests.engines.nautilus.test_binance_order_probe import Exchange
from tests.test_managed_account import job as job
from tests.test_order_probe_evidence import APPROVAL, EXPECTED, key


@pytest.fixture
def scene(job, monkeypatch):
    v = job[0]
    doc = _verified(APPROVAL, key("control"), receipt=False)
    expiry = inv._time(doc["expires_at"])
    env = SimpleNamespace(now=expiry + timedelta(minutes=3), answers=[], fail=False, verifier=v)
    env.ask = {
        k: doc[k]
        for k in [
            "tenant_id",
            "runner_id",
            "trading_mode",
            "credential_scope_id",
            "credential_scope_digest",
            "approval_id",
            "request_id",
            "instrument_id",
            "venue_account_key",
        ]
    }
    env.ask.update(
        approval_digest=EXPECTED.approval_digest,
        approval_approved_at=doc["approved_at"],
        approval_expires_at=doc["expires_at"],
        check_not_before=render_utc(expiry + timedelta(minutes=2)),
        approval_received=False,
    )
    env.venue = Exchange(env)
    monkeypatch.setattr(inv, "BinanceRestClient", lambda **kw: env.venue)
    monkeypatch.setattr(
        inv, "BinanceKeyRestrictionsReader", lambda *a, **kw: SimpleNamespace(read=_accepted)
    )
    monkeypatch.setattr(inv, "venue_proxy_from_environment", lambda _: None)

    def post(path, body, *, correlation_id):
        if path == inv.INQUIRY:
            assert body["credential_scope_id"] == EXPECTED.credential_scope_id
            return {"schema_version": 1, "investigation": env.ask}
        assert path == inv.ANSWERS
        env.answers.append((body, correlation_id))
        envelope = body["signed_answer"]
        raw = _decode(envelope["event_bytes"])
        answer = json.loads(raw)
        assert _canonical(answer) == raw and "private" not in raw.decode()
        assert answer["initiation"] == "control_recheck" and not answer["approval_received"]
        subject = (
            f"custos.order-probe.expiry-check.v1.{EXPECTED.tenant_id}.{EXPECTED.runner_id}.live."
            f"{EXPECTED.approval_id}.{answer['answer_id']}"
        ).encode()
        Ed25519PublicKey.from_public_bytes(v.registered.key.public_key).verify(
            _decode(envelope["signature"]),
            b"CUSTOS-ORDER-PROBE-EXPIRY-CHECK-V1\0"
            + len(subject).to_bytes(4, "big")
            + subject
            + len(raw).to_bytes(8, "big")
            + raw,
        )
        env.answer = answer
        if env.fail:
            raise TimeoutError
        return {
            "schema_version": 1,
            "answer_id": answer["answer_id"],
            "approval_id": answer["approval_id"],
            "effect": "closed_expired_unexecuted"
            if answer["outcome"] == "clear"
            else "moved_to_review",
        }

    v.client.post.side_effect = post
    return env


@pytest.mark.parametrize(
    "problem", ["none", "order", "position", "wrong_account", "unavailable", "conditional"]
)
def test_automatic_check_never_sends_a_venue_order(scene, problem):
    venue = scene.venue
    if problem == "order":
        instant = inv._ms(scene.now) - 20
        venue.answers["/fapi/v1/allOrders"] = [
            order("CANCELED", "0", symbol="XRPUSDT", time=instant, updateTime=instant)
        ]
    elif problem == "position":
        venue.answers["/fapi/v3/account"]["positions"] = [
            {"symbol": "XRPUSDT", "positionSide": "BOTH", "positionAmt": "-1"}
        ]
    elif problem == "wrong_account":
        venue.answers["/api/v3/account"]["uid"] = 123
    elif problem == "unavailable":
        venue.answers["/fapi/v1/allOrders"] = OSError("private")
    elif problem == "conditional":
        venue.answers["/fapi/v1/allAlgoOrders"] = [{"createTime": inv._ms(scene.now) - 1}]
    assert inv.investigate(scene.verifier, lambda: scene.now)
    assert scene.answer["outcome"] == (
        "clear"
        if problem == "none"
        else "activity_found"
        if problem in ("order", "position")
        else "query_failed"
    )
    assert not venue.sent and not venue.cancelled


def test_restart_retries_only_the_exact_pending_signed_answer(scene):
    scene.fail = True
    with pytest.raises(TimeoutError):
        inv.investigate(scene.verifier, lambda: scene.now)
    scene.fail = False
    scene.now += timedelta(minutes=1)
    scene.verifier.vault.decrypt.side_effect = AssertionError("no second read")
    assert inv.investigate(scene.verifier, lambda: scene.now)
    assert scene.answers[0][0] == scene.answers[1][0]
    assert scene.answers[0][1] != scene.answers[1][1]


@pytest.mark.parametrize(
    "field", ["tenant_id", "credential_scope_digest", "instrument_id", "check_not_before"]
)
def test_wrong_scope_or_premature_query_never_contacts_the_venue(scene, field):
    scene.ask[field] = "x" if field != "check_not_before" else render_utc(scene.now)
    with pytest.raises(ProbeRefused):
        inv.investigate(scene.verifier, lambda: scene.now)
    assert not scene.venue.asked and not scene.answers
