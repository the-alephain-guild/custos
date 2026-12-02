"""Stable synthetic signed evidence for the opening observation consumer."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from custos_toolkit.contracts.strategy_execution import canonical_json_bytes

from custos.core.machine_credential_vault import MachineCredential, _key_id
from custos.core.runtime_handoff import RuntimeHandoffRequest
from custos.core.runtime_handoff_commit import HandoffCommitReceipt, HandoffPreparedIdentity
from custos.core.runtime_handoff_flat import HandoffFlatWitness
from custos.local.handoff_commit_signing import sign_opening_observation

_NOW = 1_800_000_000
_FIXTURE = Path(__file__).with_name("fixtures") / "runtime_handoff_opening_observation_v1.json"


def _id(number: int) -> UUID:
    return UUID(f"00000000-0000-4000-8000-{number:012x}")


def _inputs():
    initial = HandoffFlatWitness(
        account_material_keccak256="0x" + "a" * 64,
        native_block=109,
        native_covered_block=110,
        native_timestamp=_NOW - 24,
        public_block=110,
        public_timestamp=_NOW - 24,
        finalized_block=108,
        finalized_block_hash="0x" + "b" * 64,
        finalized_timestamp=_NOW - 25,
    )
    receipt = HandoffCommitReceipt(
        request=RuntimeHandoffRequest(
            transfer_id=_id(1),
            control_registry_id=_id(2),
            account_scope="c" * 64,
            source_run_id=_id(3),
            source_control="local",
            source_epoch=4,
            target_run_id=_id(5),
            target_control="platform",
            target_descriptor_sha256="d" * 64,
        ),
        source_process_generation=6,
        source_registration_sha256="e" * 64,
        target_authorization_epoch=5,
        prepared=HandoffPreparedIdentity(
            tenant_id="plan43-fixture",
            target_runner_id=_id(7),
            promotion_id=_id(8),
            deployment_spec_id=_id(9),
            deployment_spec_sha256="f" * 64,
            review_sha256="1" * 64,
            source_boundary_sha256="2" * 64,
            prepared_receipt_sha256="3" * 64,
            issued_at_unix=_NOW - 29,
            expires_at_unix=_NOW - 23,
        ),
        flat=initial,
        committed_at_unix=_NOW - 24,
    )
    witness = replace(
        initial,
        native_block=120,
        native_covered_block=120,
        public_block=121,
        finalized_block=119,
        finalized_block_hash="0x" + "4" * 64,
        native_timestamp=_NOW,
        public_timestamp=_NOW,
        finalized_timestamp=_NOW - 1,
    )
    key = Ed25519PrivateKey.from_private_bytes(bytes(range(1, 33)))
    machine = MachineCredential(
        tenant_id=receipt.prepared.tenant_id,
        runner_id=receipt.prepared.target_runner_id,
        credential_id=_id(10),
        credential_version=11,
        credential_valid_until=datetime.fromtimestamp(_NOW + 30, UTC),
        machine_key_id=_key_id(key.public_key().public_bytes_raw()),
        machine_credential="rkc1.only-a-wire-fixture",
        private_key_bytes=key.private_bytes_raw(),
    )
    return receipt, witness, machine


def opening_vector() -> bytes:
    receipt, witness, machine = _inputs()
    envelope = sign_opening_observation(
        receipt, witness, machine, issued_at_unix=_NOW, maximum_age=15
    )
    return canonical_json_bytes(
        {
            "receipt": json.loads(receipt.canonical_payload()),
            "runner_public_key_hex": machine.public_key_bytes.hex(),
            "credential_expires_at_unix": int(machine.credential_valid_until.timestamp()),
            "opening_envelope": json.loads(envelope),
        }
    )


def test_opening_observation_wire_vector_is_exact():
    assert _FIXTURE.read_bytes() == opening_vector()


@pytest.mark.parametrize("case", ["mismatched_runner", "stale", "replaced_finalized_hash", "long"])
def test_opening_signer_refuses_unusable_evidence(case):
    receipt, witness, machine = _inputs()
    maximum_age = 15
    if case == "mismatched_runner":
        machine = replace(machine, runner_id=_id(12))
    elif case == "stale":
        witness = replace(witness, finalized_timestamp=_NOW - 15)
    elif case == "replaced_finalized_hash":
        witness = replace(witness, finalized_block=receipt.flat.finalized_block)
    else:
        maximum_age = 16
    with pytest.raises(ValueError):
        sign_opening_observation(
            receipt, witness, machine, issued_at_unix=_NOW, maximum_age=maximum_age
        )
