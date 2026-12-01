"""Bind an original local ownership commit to the enrolled Runner machine signer."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime

from custos_toolkit.contracts.strategy_execution import canonical_json_bytes

from custos.core.machine_credential_vault import MachineCredential
from custos.core.runtime_handoff_commit import HandoffCommitReceipt

_SIGNATURE_DOMAIN = b"CUSTOS-RUNTIME-HANDOFF-COMMIT-V1\x00"


def sign_handoff_commit(
    receipt: HandoffCommitReceipt, machine: MachineCredential, *, issued_at_unix: int
) -> bytes:
    if (
        receipt.prepared.tenant_id != machine.tenant_id
        or receipt.prepared.target_runner_id != machine.runner_id
    ):
        raise ValueError("machine credential does not name the committed tenant and target runner")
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
    message = _SIGNATURE_DOMAIN + len(document).to_bytes(8, "big") + document
    signature = machine.private_key.sign(message)
    return canonical_json_bytes(
        {
            "schema_version": 1,
            "signature_profile": "custos-runtime-handoff-commit-v1-exact-bytes",
            "document_encoding": "application/json;base64url",
            "document_bytes": base64.urlsafe_b64encode(document).decode("ascii").rstrip("="),
            "document_sha256": hashlib.sha256(document).hexdigest(),
            "signature": base64.urlsafe_b64encode(signature).decode("ascii").rstrip("="),
        }
    )
