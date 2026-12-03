"""Verify the platform owner's short-lived prepared-target statement."""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from custos_toolkit.contracts.strategy_execution import Sha256Hex, parse_and_freeze_json_object
from pydantic import AfterValidator, StrictStr, StringConstraints

from custos.local.manifest import (
    LocalDocumentModel,
    LocalVersionedDocument,
    Revision,
    Uuid4,
    parse_canonical_document,
)

_SIGNATURE_DOMAIN = b"CRUCIBLE-RUNTIME-HANDOFF-PREPARED-V1\x00"
MAX_PLATFORM_HANDOFF_RECEIPT_BYTES = 8192
_RECEIPT_LIFETIME_SECONDS = 120
PRODUCTION_HANDOFF_TRUST = Path("/private/etc/custos/plan43/platform-handoff-trust.json")
TenantId = Annotated[StrictStr, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
KeyId = Annotated[StrictStr, StringConstraints(min_length=1, max_length=128)]


def _non_nil(value: UUID) -> UUID:
    if value.int == 0:
        raise ValueError("platform identity must not be nil")
    return value


PlatformUuid = Annotated[UUID, AfterValidator(_non_nil)]


class PlatformHandoffTrustV1(LocalVersionedDocument):
    tenant_id: TenantId
    runner_id: PlatformUuid
    key_id: KeyId
    public_key_hex: Annotated[StrictStr, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class HandoffTargetDescriptorV1(LocalVersionedDocument):
    tenant_id: TenantId
    transfer_id: Uuid4
    control_registry_id: Uuid4
    source_run_id: Uuid4
    source_epoch: Revision
    account_scope: Sha256Hex
    target_deployment_instance_id: Uuid4
    live_deployment_profile_id: PlatformUuid
    live_deployment_profile_version: Revision
    live_deployment_profile_digest: Sha256Hex
    target_runner_id: PlatformUuid
    strategy_release_id: PlatformUuid
    strategy_product_id: PlatformUuid
    execution_config_digest: Sha256Hex
    credential_availability_document_digest: Sha256Hex
    credential_scope_id: PlatformUuid
    credential_scope_digest: Sha256Hex
    credential_capability_version_id: PlatformUuid


class PreparedHandoffDocumentV1(LocalDocumentModel):
    schema_version: Literal["alephain.crucible.runtime-handoff-prepared.v1"]
    target_descriptor: HandoffTargetDescriptorV1
    target_descriptor_sha256: Sha256Hex
    source_boundary_sha256: Sha256Hex
    promotion_id: PlatformUuid
    review_sha256: Sha256Hex
    deployment_spec_id: PlatformUuid
    deployment_spec_sha256: Sha256Hex
    issued_at_unix: Revision
    expires_at_unix: Revision


class PlatformHandoffEnvelopeV1(LocalVersionedDocument):
    document_encoding: Literal["application/json;base64url"]
    document_bytes: StrictStr
    document_sha256: Sha256Hex
    signature_key_id: KeyId
    signature: StrictStr

    def verify_owner_document(self, trust: PlatformHandoffTrustV1, domain: bytes) -> bytes:
        if self.signature_key_id != trust.key_id:
            raise ValueError("platform handoff receipt does not use the trusted signing key")
        document_bytes = _decode_base64url(self.document_bytes)
        signature = _decode_base64url(self.signature)
        if hashlib.sha256(document_bytes).hexdigest() != self.document_sha256:
            raise ValueError("platform handoff document digest differs")
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(trust.public_key_hex))
        message = domain + len(document_bytes).to_bytes(8, "big") + document_bytes
        try:
            key.verify(signature, message)
        except InvalidSignature:
            raise ValueError("platform handoff signature is invalid") from None
        return document_bytes


class PreparedHandoffEnvelopeV1(PlatformHandoffEnvelopeV1):
    signature_profile: Literal["crucible-runtime-handoff-prepared-v1-exact-bytes"]


def _decode_base64url(value: str) -> bytes:
    try:
        decoded = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except ValueError:
        raise ValueError("platform handoff receipt has invalid base64url") from None
    if not decoded or base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=") != value:
        raise ValueError("platform handoff receipt has noncanonical base64url")
    return decoded


def verify_prepared_handoff_receipt(
    raw: bytes, trust: PlatformHandoffTrustV1, source_boundary: bytes, *, now: int
) -> PreparedHandoffDocumentV1:
    if not 0 < len(raw) <= MAX_PLATFORM_HANDOFF_RECEIPT_BYTES:
        raise ValueError("prepared handoff receipt size is invalid")
    envelope = PreparedHandoffEnvelopeV1.model_validate(parse_and_freeze_json_object(raw))
    document_bytes = envelope.verify_owner_document(trust, _SIGNATURE_DOMAIN)

    document = parse_canonical_document(document_bytes, PreparedHandoffDocumentV1)
    if not (
        document.issued_at_unix <= now < document.expires_at_unix
        and 0 < document.expires_at_unix - document.issued_at_unix <= _RECEIPT_LIFETIME_SECONDS
    ):
        raise ValueError("prepared handoff receipt is outside its validity window")
    target = document.target_descriptor
    if target.tenant_id != trust.tenant_id or target.target_runner_id != trust.runner_id:
        raise ValueError("prepared handoff receipt does not name this tenant and host runner")
    if hashlib.sha256(target.canonical_bytes()).hexdigest() != document.target_descriptor_sha256:
        raise ValueError("prepared handoff target description digest differs")
    if hashlib.sha256(source_boundary).hexdigest() != document.source_boundary_sha256:
        raise ValueError("prepared handoff receipt does not bind the stored source boundary")

    request = parse_and_freeze_json_object(source_boundary).get("request")
    if not isinstance(request, Mapping) or any(
        request.get(field) != expected
        for field, expected in (
            ("transfer_id", str(target.transfer_id)),
            ("control_registry_id", str(target.control_registry_id)),
            ("source_run_id", str(target.source_run_id)),
            ("source_epoch", target.source_epoch),
            ("source_control", "local"),
            ("target_control", "platform"),
            ("account_scope", target.account_scope),
            ("target_run_id", str(target.target_deployment_instance_id)),
            ("target_descriptor_sha256", document.target_descriptor_sha256),
        )
    ):
        raise ValueError("prepared handoff target does not match the stored transfer")
    return document
