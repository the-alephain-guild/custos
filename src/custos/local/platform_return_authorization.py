"""Verify the platform owner's authorization for a specific new local run."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal

from custos_toolkit.contracts.strategy_execution import Sha256Hex

from custos.local.manifest import LocalDocumentModel, Revision, Uuid4, parse_canonical_document
from custos.local.prepared_handoff import (
    MAX_PLATFORM_HANDOFF_RECEIPT_BYTES,
    PlatformHandoffEnvelopeV1,
    PlatformHandoffTrustV1,
    PlatformUuid,
    TenantId,
)

if TYPE_CHECKING:
    from custos.core.platform_papertrade_stop import PlatformPapertradeStopWitness
    from custos.core.runtime_authority import RuntimeAccountIdentity
    from custos.core.runtime_handoff_commit import HandoffCommitReceipt
    from custos.local.authorization import LocalPermitAuthenticator

_SIGNATURE_DOMAIN = b"CRUCIBLE-RUNTIME-HANDOFF-RETURN-V1\x00"
_AUTHORIZATION_LIFETIME_SECONDS = 120
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class PlatformReturnSourceV1(LocalDocumentModel):
    deployment_instance_id: Uuid4
    authorization_epoch: Revision
    handoff_commit_sha256: Sha256Hex
    stop_witness_sha256: Sha256Hex


class PlatformReturnTargetV1(LocalDocumentModel):
    run_id: Uuid4
    authorization_epoch: Revision
    manifest_sha256: Sha256Hex
    permit_sha256: Sha256Hex


class PlatformReturnDocumentV1(LocalDocumentModel):
    schema_version: Literal["alephain.crucible.runtime-handoff-return.v1"]
    return_transfer_id: Uuid4
    tenant_id: TenantId
    runner_id: PlatformUuid
    control_registry_id: Uuid4
    account_scope: Sha256Hex
    source: PlatformReturnSourceV1
    target: PlatformReturnTargetV1
    issued_at_unix: Revision
    expires_at_unix: Revision


class PlatformReturnEnvelopeV1(PlatformHandoffEnvelopeV1):
    signature_profile: Literal["crucible-runtime-handoff-return-v1-exact-bytes"]


def read_signed_platform_return_document(
    raw: bytes, trust: PlatformHandoffTrustV1
) -> PlatformReturnDocumentV1:
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_PLATFORM_HANDOFF_RECEIPT_BYTES:
        raise ValueError("platform return authorization size is invalid")
    envelope = parse_canonical_document(raw, PlatformReturnEnvelopeV1)
    raw_document = envelope.verify_owner_document(trust, _SIGNATURE_DOMAIN)
    return parse_canonical_document(raw_document, PlatformReturnDocumentV1)


def verify_platform_return_authorization(
    raw: bytes,
    trust: PlatformHandoffTrustV1,
    *,
    account: RuntimeAccountIdentity,
    original: HandoffCommitReceipt,
    source: PlatformPapertradeStopWitness,
    authenticator: LocalPermitAuthenticator,
    target_manifest: bytes,
    target_permit: bytes,
    now: datetime,
) -> PlatformReturnDocumentV1:
    """Check both signatures and the exact retired source and next local authority."""
    if not isinstance(now, datetime) or now.utcoffset() != timedelta(0):
        raise ValueError("platform return authorization clock must be an aware UTC instant")
    document = read_signed_platform_return_document(raw, trust)
    current = (now - _EPOCH) // timedelta(seconds=1)
    if not (
        document.issued_at_unix <= current < document.expires_at_unix
        and 0
        < document.expires_at_unix - document.issued_at_unix
        <= _AUTHORIZATION_LIFETIME_SECONDS
    ):
        raise ValueError("platform return authorization is outside its validity window")
    if (document.tenant_id, document.runner_id) != (trust.tenant_id, trust.runner_id) or (
        original.prepared.tenant_id,
        original.prepared.target_runner_id,
    ) != (trust.tenant_id, trust.runner_id):
        raise ValueError(
            "platform return authorization does not name the trusted tenant and runner"
        )
    if not original.committed_at_unix <= source.stopped_at_unix <= document.issued_at_unix:
        raise ValueError("platform return authorization predates the retired source")
    request = original.request
    past_commit_sha256 = hashlib.sha256(original.canonical_payload().encode()).hexdigest()
    expected_source = PlatformReturnSourceV1(
        deployment_instance_id=request.target_run_id,
        authorization_epoch=original.target_authorization_epoch,
        handoff_commit_sha256=past_commit_sha256,
        stop_witness_sha256=hashlib.sha256(source.canonical_document()).hexdigest(),
    )
    if (
        document.return_transfer_id == request.transfer_id
        or document.control_registry_id != request.control_registry_id
        or document.account_scope != account.scope_digest
        or request.account_scope != account.scope_digest
        or source.account_scope != account.scope_digest
        or source.deployment_instance_id != request.target_run_id
        or source.handoff_commit_sha256 != past_commit_sha256
        or document.source != expected_source
    ):
        raise ValueError("platform return authorization does not bind the stored platform source")
    manifest, permit = authenticator.inspect_permit(
        manifest_bytes=target_manifest,
        signed_permit_bytes=target_permit,
        account=account,
        control_registry_id=request.control_registry_id,
        now=now,
    )
    approved = PlatformReturnTargetV1(
        run_id=manifest.run_id,
        authorization_epoch=permit.authorization_epoch,
        manifest_sha256=manifest.digest,
        permit_sha256=hashlib.sha256(target_permit).hexdigest(),
    )
    if (
        manifest.run_id in {request.source_run_id, request.target_run_id}
        or permit.authorization_epoch != original.target_authorization_epoch + 1
        or document.target != approved
    ):
        raise ValueError("platform return authorization does not bind the approved local run")
    return document
