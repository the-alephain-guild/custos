"""Verify both authorities over the exact platform-to-local handoff target."""

import base64
import hashlib
import json
from dataclasses import asdict
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from custos_toolkit.contracts.strategy_execution import canonical_json_bytes

from custos.core.platform_papertrade_stop import PlatformPapertradeStopWitness
from custos.core.runtime_handoff import (
    RuntimeHandoffRequest,
    SourceSessionWitness,
    SourceStopWitness,
)
from custos.core.runtime_handoff_commit import HandoffCommitReceipt, HandoffPreparedIdentity
from custos.core.runtime_handoff_flat import HandoffFlatWitness
from custos.local.authorization import SignedLocalRunPermitV1, sign_local_permit
from custos.local.manifest import parse_canonical_document
from custos.local.prepared_handoff import PlatformHandoffTrustV1
from tests.test_local_permit import NOW, materials


@pytest.fixture
def return_material(tmp_path):
    manifest, permit, operator, authenticator, _ = materials(tmp_path)
    now = int(NOW.timestamp())
    account = manifest.account_identity
    request = RuntimeHandoffRequest(
        transfer_id=uuid4(),
        control_registry_id=permit.control_registry_id,
        account_scope=account.scope_digest,
        source_run_id=uuid4(),
        source_control="local",
        source_epoch=1,
        target_run_id=uuid4(),
        target_control="platform",
        target_descriptor_sha256="a" * 64,
    )
    original = HandoffCommitReceipt(
        request=request,
        source_process_generation=2,
        source_registration_sha256="b" * 64,
        target_authorization_epoch=2,
        prepared=HandoffPreparedIdentity(
            "test-platform",
            uuid4(),
            uuid4(),
            uuid4(),
            "c" * 64,
            "d" * 64,
            "e" * 64,
            "f" * 64,
            now - 100,
            now - 80,
        ),
        flat=HandoffFlatWitness(
            "0x" + "a" * 64, 100, 101, now - 90, 100, now - 90, 99, "0x" + "b" * 64, now - 91
        ),
        committed_at_unix=now - 85,
    )
    source = PlatformPapertradeStopWitness(
        deployment_instance_id=request.target_run_id,
        owner_id=uuid4(),
        process_epoch=3,
        store_id=uuid4(),
        store_sequence=50,
        account_scope=account.scope_digest,
        handoff_commit_sha256=hashlib.sha256(original.canonical_payload().encode()).hexdigest(),
        stop_fingerprint="c" * 64,
        stop_generation=2,
        stopped_at_unix=now - 10,
        flat=SourceStopWitness(
            SourceSessionWitness("0x" + "a" * 40, uuid4(), 15, "0x" + "c" * 64, 111, now - 11),
            112,
        ),
    )
    permit = permit.model_copy(update={"authorization_epoch": 3})
    permit_raw = sign_local_permit(permit, operator)
    owner = Ed25519PrivateKey.from_private_bytes(bytes([13]) * 32)
    trust = PlatformHandoffTrustV1(
        schema_version=1,
        tenant_id=original.prepared.tenant_id,
        runner_id=original.prepared.target_runner_id,
        key_id="fixture-platform-owner",
        public_key_hex=owner.public_key().public_bytes_raw().hex(),
    )
    payload = {
        "schema_version": "alephain.crucible.runtime-handoff-return.v1",
        "return_transfer_id": str(uuid4()),
        "tenant_id": trust.tenant_id,
        "runner_id": str(trust.runner_id),
        "control_registry_id": str(request.control_registry_id),
        "account_scope": account.scope_digest,
        "source": {
            "deployment_instance_id": str(request.target_run_id),
            "authorization_epoch": 2,
            "handoff_commit_sha256": source.handoff_commit_sha256,
            "stop_witness_sha256": hashlib.sha256(source.canonical_document()).hexdigest(),
        },
        "target": {
            "run_id": str(manifest.run_id),
            "authorization_epoch": 3,
            "manifest_sha256": manifest.digest,
            "permit_sha256": hashlib.sha256(permit_raw).hexdigest(),
        },
        "issued_at_unix": now - 5,
        "expires_at_unix": now + 45,
    }
    return (
        payload,
        owner,
        trust,
        operator,
        {
            "account": account,
            "original": original,
            "source": source,
            "authenticator": authenticator,
            "target_manifest": manifest.canonical_bytes(),
            "target_permit": permit_raw,
            "now": NOW,
        },
    )


def _owner_envelope(payload, owner, *, domain=b"CRUCIBLE-RUNTIME-HANDOFF-RETURN-V1\x00"):
    raw = canonical_json_bytes(payload)
    signature = owner.sign(domain + len(raw).to_bytes(8, "big") + raw)
    return canonical_json_bytes(
        {
            "schema_version": 1,
            "signature_profile": "crucible-runtime-handoff-return-v1-exact-bytes",
            "document_encoding": "application/json;base64url",
            "document_bytes": base64.urlsafe_b64encode(raw).decode().rstrip("="),
            "document_sha256": hashlib.sha256(raw).hexdigest(),
            "signature_key_id": "fixture-platform-owner",
            "signature": base64.urlsafe_b64encode(signature).decode().rstrip("="),
        }
    )


def test_return_authorization_binds_both_signers_and_the_next_epoch(return_material):
    from custos.local.platform_return_authorization import verify_platform_return_authorization

    payload, owner, trust, _, inputs = return_material
    result = verify_platform_return_authorization(_owner_envelope(payload, owner), trust, **inputs)
    assert result.model_dump(mode="json") == payload


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("wrong_domain", "signature is invalid"),
        ("wrong_tenant", "tenant and runner"),
        ("expired", "validity window"),
        ("predates_stop", "predates the retired source"),
        ("stop_substitution", "stored platform source"),
        ("original_commit", "stored platform source"),
        ("same_transfer", "stored platform source"),
        ("target_permit", "approved local run"),
        ("skips_epoch", "approved local run"),
        ("both_signers_skip_epoch", "approved local run"),
        ("invalid_operator_signature", "permit signature is invalid"),
    ],
)
def test_return_authorization_rejects_wrong_authorities_and_evidence(
    return_material, fault, reason
):
    from custos.local.platform_return_authorization import verify_platform_return_authorization

    payload, owner, trust, operator, inputs = return_material
    domain = b"CRUCIBLE-RUNTIME-HANDOFF-RETURN-V1\x00"
    if fault == "wrong_domain":
        domain = b"CRUCIBLE-RUNTIME-HANDOFF-PREPARED-V1\x00"
    elif fault == "wrong_tenant":
        payload["tenant_id"] = "another-tenant"
    elif fault == "expired":
        inputs["now"] += timedelta(seconds=45)
    elif fault == "predates_stop":
        payload["issued_at_unix"] = inputs["source"].stopped_at_unix - 1
    elif fault == "stop_substitution":
        payload["source"]["stop_witness_sha256"] = "0" * 64
    elif fault == "original_commit":
        payload["source"]["handoff_commit_sha256"] = "0" * 64
    elif fault == "same_transfer":
        payload["return_transfer_id"] = str(inputs["original"].request.transfer_id)
    elif fault == "target_permit":
        payload["target"]["permit_sha256"] = "0" * 64
    elif fault == "skips_epoch":
        payload["target"]["authorization_epoch"] = 4
    elif fault == "both_signers_skip_epoch":
        signed = parse_canonical_document(inputs["target_permit"], SignedLocalRunPermitV1)
        wrong_epoch = signed.permit.model_copy(update={"authorization_epoch": 4})
        inputs["target_permit"] = sign_local_permit(wrong_epoch, operator)
        payload["target"]["authorization_epoch"] = 4
        payload["target"]["permit_sha256"] = hashlib.sha256(inputs["target_permit"]).hexdigest()
    elif fault == "invalid_operator_signature":
        permit = json.loads(inputs["target_permit"])
        permit["signature_base64"] = base64.b64encode(b"x" * 64).decode()
        inputs["target_permit"] = canonical_json_bytes(permit)
        payload["target"]["permit_sha256"] = hashlib.sha256(inputs["target_permit"]).hexdigest()
    with pytest.raises(ValueError, match=reason):
        verify_platform_return_authorization(
            _owner_envelope(payload, owner, domain=domain), trust, **inputs
        )


@pytest.mark.asyncio
async def test_preparation_rechecks_owner_expiry_after_venue_observation(
    return_material, monkeypatch
):
    from custos.engines.nautilus import production_handoff as handoff

    payload, owner, trust, _, inputs = return_material
    account = inputs["account"]
    context = SimpleNamespace(
        authority=SimpleNamespace(trading_mode="live"),
        spec={"connector": "papertrade", "nautilus_config": {"venue": asdict(account)}},
    )
    source = inputs["source"]
    guard = SimpleNamespace(
        verify_platform_handoff_opening=lambda _: inputs["original"],
        verify_platform_return_source=lambda *_: source,
    )
    clocks = iter((NOW, NOW + timedelta(seconds=45)))
    monkeypatch.setattr(handoff, "datetime", SimpleNamespace(now=lambda _: next(clocks)))
    observed = False

    async def observe(*_, maximum_age):
        nonlocal observed
        assert maximum_age == 15
        observed = True
        return source, None

    monkeypatch.setattr(handoff, "observe_platform_return_venue", observe)
    with pytest.raises(ValueError, match="validity window"):
        await handoff.prepare_platform_return(
            guard,
            object(),
            object(),
            context,
            object(),
            authorization=_owner_envelope(payload, owner),
            trust=trust,
            authenticator=inputs["authenticator"],
            target_manifest=inputs["target_manifest"],
            target_permit=inputs["target_permit"],
        )
    assert observed
