"""Bind an original local ownership commit to the enrolled Runner machine signer."""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import asdict
from datetime import UTC, datetime

from custos_toolkit.contracts.strategy_execution import canonical_json_bytes

from custos.core.machine_credential_vault import MachineCredential
from custos.core.platform_papertrade_stop import PlatformPapertradeStopWitness
from custos.core.runtime_handoff_commit import HandoffCommitReceipt
from custos.core.runtime_handoff_flat import (
    OPENING_OBSERVATION_MAX_AGE_SECONDS,
    HandoffFlatWitness,
    PapertradeOpeningObservation,
)

_SIGNATURE_DOMAIN = b"CUSTOS-RUNTIME-HANDOFF-COMMIT-V1\x00"
_OPENING_DOMAIN = b"CUSTOS-RUNTIME-HANDOFF-OPENING-OBSERVATION-V1\x00"
_RETURN_SOURCE_DOMAIN = b"CUSTOS-RUNTIME-HANDOFF-RETURN-SOURCE-V1\x00"


def _assert_host_signer(receipt: HandoffCommitReceipt, machine: MachineCredential) -> None:
    if (
        receipt.prepared.tenant_id != machine.tenant_id
        or receipt.prepared.target_runner_id != machine.runner_id
    ):
        raise ValueError("machine credential does not name the committed tenant and target runner")


def sign_handoff_commit(
    receipt: HandoffCommitReceipt, machine: MachineCredential, *, issued_at_unix: int
) -> bytes:
    _assert_host_signer(receipt, machine)
    if type(issued_at_unix) is not int or issued_at_unix < receipt.committed_at_unix:
        raise ValueError("handoff attestation cannot predate the ownership commit")
    machine.assert_active(now=datetime.fromtimestamp(issued_at_unix, UTC))
    original = receipt.canonical_payload().encode("ascii")
    document = canonical_json_bytes(
        {
            "schema_version": "alephain.custos.runtime-handoff-commit.v1",
            "tenant_id": machine.tenant_id,
            "runner_id": str(machine.runner_id),
            "credential_id": str(machine.credential_id),
            "credential_version": machine.credential_version,
            "machine_key_id": machine.machine_key_id,
            "issued_at_unix": issued_at_unix,
            "receipt": json.loads(original),
            "receipt_sha256": hashlib.sha256(original).hexdigest(),
        }
    )
    return _sign_envelope(
        document, machine, _SIGNATURE_DOMAIN, "custos-runtime-handoff-commit-v1-exact-bytes"
    )


def sign_opening_observation(
    receipt: HandoffCommitReceipt,
    observation: PapertradeOpeningObservation,
    machine: MachineCredential,
    *,
    issued_at_unix: int,
    maximum_age: int,
) -> bytes:
    _assert_host_signer(receipt, machine)
    witness = observation.flat
    if type(issued_at_unix) is not int or issued_at_unix < receipt.committed_at_unix:
        raise ValueError("opening attestation cannot predate the ownership commit")
    if type(maximum_age) is not int or not 0 < maximum_age <= OPENING_OBSERVATION_MAX_AGE_SECONDS:
        raise ValueError("opening attestation requires a bounded observation lifetime")
    machine.assert_active(now=datetime.fromtimestamp(issued_at_unix, UTC))
    witness.require_not_behind(receipt.flat)
    witness.require_fresh(now=issued_at_unix, maximum_age=maximum_age)
    expires_at_unix = min(
        min(witness.native_timestamp, witness.public_timestamp, witness.finalized_timestamp)
        + maximum_age,
        int(machine.credential_valid_until.timestamp()),
    )
    if expires_at_unix <= issued_at_unix:
        raise ValueError("opening observation has no remaining validity")
    document = canonical_json_bytes(
        {
            "schema_version": "alephain.custos.runtime-handoff-opening-observation.v1",
            "tenant_id": machine.tenant_id,
            "runner_id": str(machine.runner_id),
            "credential_id": str(machine.credential_id),
            "credential_version": machine.credential_version,
            "machine_key_id": machine.machine_key_id,
            "issued_at_unix": issued_at_unix,
            "expires_at_unix": expires_at_unix,
            "transfer_id": str(receipt.request.transfer_id),
            "target_deployment_instance_id": str(receipt.request.target_run_id),
            "target_authorization_epoch": receipt.target_authorization_epoch,
            "target_generation": 1,
            "account_scope": receipt.request.account_scope,
            "deployment_spec_id": str(receipt.prepared.deployment_spec_id),
            "deployment_spec_sha256": receipt.prepared.deployment_spec_sha256,
            "receipt_sha256": hashlib.sha256(
                receipt.canonical_payload().encode("ascii")
            ).hexdigest(),
            "flat": asdict(witness),
            "settlement_cash": asdict(observation.settlement_cash),
        }
    )
    return _sign_envelope(
        document,
        machine,
        _OPENING_DOMAIN,
        "custos-runtime-handoff-opening-observation-v1-exact-bytes",
    )


def sign_platform_return_source(
    original: HandoffCommitReceipt,
    source: PlatformPapertradeStopWitness,
    flat: HandoffFlatWitness,
    machine: MachineCredential,
    *,
    issued_at_unix: int,
    maximum_age: int,
) -> bytes:
    """Attest to the retired platform source and the fresh independent venue check."""
    _assert_host_signer(original, machine)
    original_sha256 = hashlib.sha256(original.canonical_payload().encode()).hexdigest()
    if (
        source.deployment_instance_id != original.request.target_run_id
        or source.account_scope != original.request.account_scope
        or source.handoff_commit_sha256 != original_sha256
        or not 2 <= original.target_authorization_epoch < 2**63 - 1
        or source.stop_generation < 2
        or source.flat.checkpoint.journal_id.int == 0
    ):
        raise ValueError("platform return source differs from the original ownership commit")
    if (
        type(issued_at_unix) is not int
        or not original.committed_at_unix <= source.stopped_at_unix <= issued_at_unix
        or flat.finalized_timestamp < source.stopped_at_unix
    ):
        raise ValueError("platform return proof requires finalized coverage after retirement")
    if type(maximum_age) is not int or not 0 < maximum_age <= OPENING_OBSERVATION_MAX_AGE_SECONDS:
        raise ValueError("platform return proof requires a bounded observation lifetime")
    machine.assert_active(now=datetime.fromtimestamp(issued_at_unix, UTC))
    flat.require_stop(source.flat)
    flat.require_not_behind(original.flat)
    flat.require_fresh(now=issued_at_unix, maximum_age=maximum_age)
    expires_at_unix = min(
        min(flat.native_timestamp, flat.public_timestamp, flat.finalized_timestamp) + maximum_age,
        int(machine.credential_valid_until.timestamp()),
    )
    if expires_at_unix <= issued_at_unix:
        raise ValueError("platform return proof has no remaining validity")
    witness = source.canonical_document()
    document = canonical_json_bytes(
        {
            "schema_version": "alephain.custos.runtime-handoff-return-source.v1",
            "tenant_id": machine.tenant_id,
            "runner_id": str(machine.runner_id),
            "credential_id": str(machine.credential_id),
            "credential_version": machine.credential_version,
            "machine_key_id": machine.machine_key_id,
            "issued_at_unix": issued_at_unix,
            "expires_at_unix": expires_at_unix,
            "original_transfer_id": str(original.request.transfer_id),
            "control_registry_id": str(original.request.control_registry_id),
            "platform_authorization_epoch": original.target_authorization_epoch,
            "stop_witness": json.loads(witness),
            "stop_witness_sha256": hashlib.sha256(witness).hexdigest(),
            "venue_flat": asdict(flat),
        }
    )
    return _sign_envelope(
        document,
        machine,
        _RETURN_SOURCE_DOMAIN,
        "custos-runtime-handoff-return-source-v1-exact-bytes",
    )


def _sign_envelope(
    document: bytes, machine: MachineCredential, domain: bytes, signature_profile: str
) -> bytes:
    message = domain + len(document).to_bytes(8, "big") + document
    signature = machine.private_key.sign(message)
    return canonical_json_bytes(
        {
            "schema_version": 1,
            "signature_profile": signature_profile,
            "document_encoding": "application/json;base64url",
            "document_bytes": base64.urlsafe_b64encode(document).decode("ascii").rstrip("="),
            "document_sha256": hashlib.sha256(document).hexdigest(),
            "signature": base64.urlsafe_b64encode(signature).decode("ascii").rstrip("="),
        }
    )
