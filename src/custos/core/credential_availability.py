"""Offline V1 credential availability interop. No vault, key registration or upload.

These checks bind the existing signed documents to each other. A capability
readback and a key permission response alone do not establish current balances,
account configuration, strategy readiness or permission to sign.
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from custos.core.order_probe_evidence import (
    ConfirmedProbe,
    ProbeKey,
    _canonical,
    _time,
    _uuid,
    verify_probe_pair,
)

SCHEMA = "alephain.custos.credential-scope-availability.v1"


@dataclass(frozen=True)
class RegisteredCapability:
    version_id: str
    version: int
    manifest_digest: str
    engine_binding_id: str
    key: ProbeKey


def availability_preimage(document: dict[str, Any]) -> bytes:
    """Match CustosCredentialScopeAvailabilityV1::signing_preimage in CONTROL."""
    return SCHEMA.encode() + b"\0" + _canonical(document)


def verify_availability_bundle(
    *,
    approval: dict[str, Any],
    receipt: dict[str, Any],
    availability: dict[str, Any],
    expected: ConfirmedProbe,
    control: ProbeKey,
    registered: RegisteredCapability,
    now: datetime,
) -> None:
    """Check the first issuance only. Reject missing, mismatched and stale inputs."""
    signed_at = verify_probe_pair(
        approval, receipt, expected=expected, control=control, runner=registered.key, now=now
    )
    if not isinstance(availability, dict) or set(availability) != {"document", "signature_base64"}:
        raise ValueError("invalid credential envelope")
    doc = availability["document"]
    if (
        not isinstance(doc, dict)
        or not {"availability_receipt_id", "issued_at", "expires_at"} <= doc.keys()
    ):
        raise ValueError("incomplete credential document")
    if (
        type(registered.version) is not int
        or not 0 < registered.version < 2**64
        or not re.fullmatch("[a-f0-9]{64}", registered.manifest_digest)
    ):
        raise ValueError("invalid registered capability")
    matched = {
        "schema_version": SCHEMA,
        "availability_receipt_id": _uuid(doc["availability_receipt_id"]),
        "tenant_id": expected.tenant_id,
        "runner_id": expected.runner_id,
        "capability_version_id": _uuid(registered.version_id),
        "capability_version": registered.version,
        "capability_manifest_digest": registered.manifest_digest,
        "engine_binding_id": _uuid(registered.engine_binding_id),
        "key_id": registered.key.key_id,
        "credential_scope_id": expected.credential_scope_id,
        "credential_scope_digest": expected.credential_scope_digest,
        "scope_kind": "live_non_withdraw",
        "execution_channel": "live_venue",
        "issued_at": doc["issued_at"],
        "expires_at": doc["expires_at"],
    }
    if _canonical(doc) != _canonical(matched):
        raise ValueError("credential binding differs")
    issued, expires = _time(doc["issued_at"]), _time(doc["expires_at"])
    if not signed_at <= issued <= now < expires <= issued + timedelta(hours=24):
        raise ValueError("credential validity window differs")
    text = availability["signature_base64"]
    if not isinstance(text, str) or len(text) != 88:
        raise ValueError("invalid credential signature encoding")
    signature = base64.b64decode(text, validate=True)
    if base64.b64encode(signature).decode() != text:
        raise ValueError("noncanonical credential signature")
    try:
        Ed25519PublicKey.from_public_bytes(registered.key.public_key).verify(
            signature, availability_preimage(matched)
        )
    except InvalidSignature:
        raise ValueError("invalid credential signature") from None
