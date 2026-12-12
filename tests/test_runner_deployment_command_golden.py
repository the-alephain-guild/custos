from __future__ import annotations

import base64
import hashlib
import json
from copy import deepcopy
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from custos.contracts import (
    CrucibleDomainEventVerifier,
    CrucibleRunnerDeploymentCommandV1,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "docs/authority/runner-deployment-command-golden-v1.json"
SIDECAR = FIXTURE.with_suffix(FIXTURE.suffix + ".sha256")
SNAPSHOT = ROOT / "docs/authority/ecosystem-authority.json"
PRODUCER_RECEIPT = (
    ROOT / "docs/authority/receipts/vendor/crucible-runner-command-publication-v1.json"
)
KEY_ID = "fixture-domain-key-v1"
PRIVATE_KEY = Ed25519PrivateKey.from_private_bytes(bytes(range(1, 33)))


def _fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _recursively_sorted(value: object) -> object:
    if isinstance(value, dict):
        return {key: _recursively_sorted(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [_recursively_sorted(item) for item in value]
    return value


def _producer_event_bytes(case: dict) -> bytes:
    event = dict(case["event_document"])
    event["payload"] = _recursively_sorted(event["payload"])
    return json.dumps(
        event,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _signed(case: dict) -> tuple[bytes, CrucibleDomainEventVerifier]:
    subject = case["subject"]
    event_bytes = _producer_event_bytes(case)
    subject_bytes = subject.encode("utf-8")
    framed = b"".join(
        (
            b"CRUCIBLE-DOMAIN-EVENT-V1\0",
            len(subject_bytes).to_bytes(4, "big"),
            subject_bytes,
            len(event_bytes).to_bytes(8, "big"),
            event_bytes,
        )
    )
    envelope = {
        "schema_version": 1,
        "signature_profile": "crucible-domain-event-v1-exact-bytes",
        "event_encoding": "application/json;base64url",
        "event_bytes": _base64url(event_bytes),
        "signature_key_id": KEY_ID,
        "signature": _base64url(PRIVATE_KEY.sign(framed)),
    }
    data = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
    return data, CrucibleDomainEventVerifier(KEY_ID, PRIVATE_KEY.public_key())


@pytest.mark.parametrize(
    ("case_name", "generation", "lifecycle_state", "deployment_instance_id", "development"),
    [
        (
            "deployment_spec_ready_for_runner",
            1,
            "running",
            "20000000-0000-4000-8000-000000000002",
            False,
        ),
        (
            "deployment_instance_desired_state_changed",
            2,
            "paused",
            "20000000-0000-4000-8000-000000000002",
            False,
        ),
        (
            "deployment_spec_ready_for_runner_development_source",
            1,
            "running",
            "22000000-0000-4000-8000-000000000022",
            True,
        ),
    ],
)
def test_crucible_golden_commands_parse_through_real_signature_verifier(
    case_name: str,
    generation: int,
    lifecycle_state: str,
    deployment_instance_id: str,
    development: bool,
) -> None:
    case = next(value for value in _fixture()["cases"] if value["name"] == case_name)
    payload = case["event_document"]["payload"]
    assert payload["mode"] == "sandbox"
    assert "trading_mode" not in payload
    assert payload["deployment_spec"]["trading_mode"] == "sandbox"

    data, verifier = _signed(case)
    verifier.verify(subject=case["subject"], data=data)
    command = CrucibleRunnerDeploymentCommandV1.from_verified_signed_envelope(
        signed_envelope_bytes=data,
        subject=case["subject"],
    )
    assert command.command_fingerprint == case["command_fingerprint"]
    spec = command.to_runtime_spec()

    assert spec.generation == generation
    assert spec.lifecycle_state.value == lifecycle_state
    assert str(spec.deployment_instance_id) == deployment_instance_id
    assert command.is_development_source is development
    if development:
        assert spec.trading_mode.value == "sandbox"
        assert spec.artifact_source.snapshot.promotable is False
        assert spec.promotion_id is None
        assert spec.promotion_evidence_digest is None


def _development_case(mode: str, **fields: object) -> dict:
    from custos.contracts.deployment import canonical_deployment_spec_digest

    case = next(case for case in _fixture()["cases"] if case["name"].endswith("development_source"))
    event = case["event_document"]
    payload = event["payload"]
    spec = payload["deployment_spec"]
    event["event_plane"]["trading_mode"] = payload["mode"] = spec["trading_mode"] = mode
    case["subject"] = case["subject"].rsplit(".", 1)[0] + "." + mode
    if mode == "testnet":
        spec["execution_channel"]["channel_type"] = "testnet_venue"
        spec["execution_config"]["sandbox"] = None
    spec.update(fields)
    payload["deployment_spec_digest"] = canonical_deployment_spec_digest(spec)
    return case


def _parse_signed(case: dict) -> CrucibleRunnerDeploymentCommandV1:
    data, verifier = _signed(case)
    verifier.verify(subject=case["subject"], data=data)
    return CrucibleRunnerDeploymentCommandV1.from_verified_signed_envelope(
        signed_envelope_bytes=data, subject=case["subject"]
    )


def test_testnet_development_command_checks_mode_and_rejects_promotion() -> None:
    for mode in ("sandbox", "testnet"):
        command = _parse_signed(_development_case(mode))
        assert command.to_runtime_spec().trading_mode.value == mode
        for field in ("promotion_id", "promotion_evidence_digest"):
            with pytest.raises(ValueError, match="cannot be promoted"):
                _parse_signed(_development_case(mode, **{field: "x"}))
    with pytest.raises(ValueError, match="development source"):
        _parse_signed(_development_case("live"))
    with pytest.raises(ValueError, match="trading_mode"):
        _parse_signed(_development_case("testnet", trading_mode="sandbox"))


def test_outer_trading_mode_alias_is_rejected_without_fallback() -> None:
    case = deepcopy(_fixture()["cases"][0])
    payload = case["event_document"]["payload"]
    payload["trading_mode"] = payload.pop("mode")
    data, verifier = _signed(case)

    verifier.verify(subject=case["subject"], data=data)
    with pytest.raises(ValueError, match="open or incomplete"):
        CrucibleRunnerDeploymentCommandV1.from_verified_signed_envelope(
            signed_envelope_bytes=data,
            subject=case["subject"],
        )


def test_risk_policy_snapshot_digest_is_verified_without_business_interpretation() -> None:
    case = deepcopy(_fixture()["cases"][0])
    case["event_document"]["payload"]["deployment_spec"]["risk_policy"]["max_notional_leverage"] = (
        "99"
    )
    data, verifier = _signed(case)

    verifier.verify(subject=case["subject"], data=data)
    with pytest.raises(ValueError, match="risk policy digest differs"):
        CrucibleRunnerDeploymentCommandV1.from_verified_signed_envelope(
            signed_envelope_bytes=data,
            subject=case["subject"],
        )


def test_current_policy_owned_cooldown_is_accepted_without_business_interpretation() -> None:
    case = deepcopy(_fixture()["cases"][0])
    policy = case["event_document"]["payload"]["deployment_spec"]["risk_policy"]
    assert policy["cooldown_seconds"] == 300

    data, verifier = _signed(case)
    verifier.verify(subject=case["subject"], data=data)
    command = CrucibleRunnerDeploymentCommandV1.from_verified_signed_envelope(
        signed_envelope_bytes=data,
        subject=case["subject"],
    )
    assert command.deployment_spec["risk_policy"] == policy


def test_golden_hash_matches_snapshot_sidecar_and_producer_receipt() -> None:
    raw = FIXTURE.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    snapshot = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    authority = snapshot["runner_command_golden_fixture"]
    receipt = json.loads(PRODUCER_RECEIPT.read_text(encoding="utf-8"))
    producer_assets = {asset["path"]: asset for asset in receipt["contract_assets"]}

    assert authority["sha256"] == digest
    assert SIDECAR.read_text(encoding="ascii") == f"{digest}  {FIXTURE.name}\n"
    assert producer_assets[authority["path"]]["sha256"] == digest
    assert producer_assets[authority["path"]]["size_bytes"] == len(raw)

    sidecar_raw = SIDECAR.read_bytes()
    sidecar_asset = producer_assets[authority["sha256_sidecar"]]
    assert sidecar_asset["sha256"] == hashlib.sha256(sidecar_raw).hexdigest()
    assert sidecar_asset["size_bytes"] == len(sidecar_raw)
    assert receipt["contract_evolution"] == {
        "current_production_version": 1,
        "feature_changes": "IN_PLACE_V1",
        "runtime_compatibility_layers_allowed": False,
        "v2_requires_external_production_consumer": True,
        "v2_requires_explicit_migration_window": True,
    }
