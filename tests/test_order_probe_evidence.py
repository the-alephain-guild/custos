"""Use the CONTROL contract's public vectors, never a machine or venue key."""

import base64
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from custos.core.order_probe_evidence import ConfirmedProbe, ProbeKey, verify_probe_pair

DATA = json.loads((Path(__file__).parent / "fixtures/order_probe_v1.json").read_bytes())
EXPECTED = ConfirmedProbe(
    "tenant-alpha",
    "44444444-4444-4444-8444-444444444444",
    "12121212-1212-4212-8212-121212121212",
    "b" * 64,
    "123456789",
    "c0c0c0c0-c0c0-4c0c-8c0c-c0c0c0c0c0c0",
    "e1e1e1e1-e1e1-4e1e-8e1e-e1e1e1e1e1e1",
    "28f788107abff2aee21760475995ea8870a92f4ed9111a5b863eab3fbfec7225",
)
NOW = datetime(2026, 12, 28, 9, 12, tzinfo=UTC)


def key(role):
    data = DATA[role]
    return ProbeKey(data["key_id"], base64.urlsafe_b64decode(data["public_key_base64url"] + "="))


APPROVAL = DATA["control"]["vectors"]["live_buy"]
PASSED = DATA["runner"]["vectors"]["passed"]


def check(receipt=PASSED, approval=APPROVAL, expected=EXPECTED, now=NOW):
    verify_probe_pair(
        approval, receipt, control=key("control"), runner=key("runner"), expected=expected, now=now
    )


def test_control_signed_bytes_and_runner_signed_bytes_are_compatible():
    check()


@pytest.mark.parametrize(
    "name", ["filled_partially", "terminal_unknown_without_venue_order_id", "local_rejected"]
)
def test_only_the_canceled_no_fill_case_passes(name):
    with pytest.raises(ValueError):
        check(DATA["runner"]["vectors"][name])


@pytest.mark.parametrize("field", list(ConfirmedProbe.__annotations__))
def test_every_local_binding_is_required(field):
    with pytest.raises(ValueError):
        check(expected=replace(EXPECTED, **{field: "987"}))


@pytest.mark.parametrize(
    "field", ["event_bytes", "signature", "signature_profile", "signature_key_id"]
)
def test_corruption_or_a_new_purpose_is_refused(field):
    for role in ("approval", "receipt"):
        original = APPROVAL if role == "approval" else PASSED
        with pytest.raises(ValueError):
            check(**{role: {**original, field: original[field] + "A"}})


def test_no_future_observations():
    with pytest.raises(ValueError):
        check(now=NOW.replace(minute=11))


def signed_receipt(change, *, compact=True):
    data = json.loads(base64.urlsafe_b64decode(PASSED["event_bytes"] + "=="))
    change(data)
    raw = json.dumps(data, sort_keys=True, separators=(",", ":") if compact else None).encode()
    subject = f"custos.order-probe.receipt.v1.{EXPECTED.tenant_id}.{EXPECTED.runner_id}.live.{EXPECTED.approval_id}.{EXPECTED.execution_id}".encode()
    frame = (
        b"CUSTOS-ORDER-PROBE-RECEIPT-V1\0"
        + len(subject).to_bytes(4, "big")
        + subject
        + len(raw).to_bytes(8, "big")
        + raw
    )
    signer = Ed25519PrivateKey.from_private_bytes(b"\x52" * 32)
    return {
        **PASSED,
        "event_bytes": base64.urlsafe_b64encode(raw).rstrip(b"=").decode(),
        "signature": base64.urlsafe_b64encode(signer.sign(frame)).rstrip(b"=").decode(),
    }


def test_correct_signature_cannot_replace_canonical_bytes():
    assert signed_receipt(lambda _: None) == PASSED
    with pytest.raises(ValueError):
        check(signed_receipt(lambda _: None, compact=False))


@pytest.mark.parametrize(
    "change",
    [
        lambda r: r["order"].update(price="2.1", notional="12.6"),
        lambda r: r["order"].update(notional="10"),
        lambda r: r["order"].update(terminal_status="open"),
        lambda r: r.update(filled_quantity="0.1"),
        lambda r: r.update(exposure_at_signing="1"),
        lambda r: r.update(final_query_at=r["started_at"]),
        lambda r: r["venue_time_check"].update(abs_skew_millis=31000),
        lambda r: r.update(credential_scope_digest="a" * 64),
        lambda r: r.update(client_order_id="not-the-approved-order"),
        lambda r: r.update(unexpected=True),
    ],
)
def test_even_signed_inconsistent_results_fail(change):
    with pytest.raises(ValueError):
        check(signed_receipt(change))
