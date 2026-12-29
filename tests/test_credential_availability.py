"""Test signatures from the public CONTROL vector stay in memory."""

import base64
import json
from datetime import timedelta

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from custos.core.credential_availability import RegisteredCapability, verify_availability_bundle
from tests.test_order_probe_evidence import APPROVAL, EXPECTED, NOW, PASSED, key

CAPABILITY = RegisteredCapability(
    "10000000-0000-4000-8000-000000000001",
    1,
    "a" * 64,
    "20000000-0000-4000-8000-000000000002",
    key("runner"),
)


def sample(**changes):
    doc = {
        "schema_version": "alephain.custos.credential-scope-availability.v1",
        "availability_receipt_id": "90000000-0000-4000-8000-000000000009",
        "tenant_id": EXPECTED.tenant_id,
        "runner_id": EXPECTED.runner_id,
        "capability_version_id": CAPABILITY.version_id,
        "capability_version": 1,
        "capability_manifest_digest": CAPABILITY.manifest_digest,
        "engine_binding_id": CAPABILITY.engine_binding_id,
        "key_id": CAPABILITY.key.key_id,
        "credential_scope_id": EXPECTED.credential_scope_id,
        "credential_scope_digest": EXPECTED.credential_scope_digest,
        "scope_kind": "live_non_withdraw",
        "execution_channel": "live_venue",
        "issued_at": "2026-12-28T09:12:00Z",
        "expires_at": "2026-12-29T09:12:00Z",
        **changes,
    }
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    sig = Ed25519PrivateKey.from_private_bytes(b"\x52" * 32).sign(
        b"alephain.custos.credential-scope-availability.v1\0" + raw
    )
    return {"document": doc, "signature_base64": base64.b64encode(sig).decode()}


def check(availability, now=NOW):
    verify_availability_bundle(
        approval=APPROVAL,
        receipt=PASSED,
        availability=availability,
        expected=EXPECTED,
        control=key("control"),
        registered=CAPABILITY,
        now=now,
    )


def test_exact_24_hour_window_without_a_second_machine_key():
    check(sample())
    check(sample(), NOW + timedelta(hours=24, microseconds=-1))
    with pytest.raises(ValueError):
        check(sample(), NOW + timedelta(hours=24))


@pytest.mark.parametrize(
    "fields",
    [
        {"issued_at": "2026-12-28T09:10:00Z", "expires_at": "2026-12-29T09:10:00Z"},
        {"issued_at": "2026-12-28T09:13:00Z"},
        {"expires_at": "2026-12-29T09:12:00.001Z"},
        {"credential_scope_digest": "f" * 64},
        {"key_id": "unregistered"},
        {"capability_version": True},
        {"capability_version": 2},
        {"engine_binding_id": CAPABILITY.version_id},
        {"tenant_id": "other"},
        {"scope_kind": "withdraw"},
        {"execution_channel": "sandbox"},
        {"undeclared": "field"},
        {"availability_receipt_id": "00000000-0000-0000-0000-000000000000"},
    ],
)
def test_correct_signature_on_a_different_or_stale_scope_is_not_enough(fields):
    with pytest.raises(ValueError):
        check(sample(**fields))


def test_mismatched_signature_is_rejected():
    value = sample()
    value["signature_base64"] = base64.b64encode(bytes(64)).decode()
    with pytest.raises(ValueError, match="invalid credential signature"):
        check(value)
