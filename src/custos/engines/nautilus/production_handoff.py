"""Independently observe the venue after the original handoff source has stopped."""

from __future__ import annotations

import asyncio
import hashlib
import time
from typing import cast

from custos.core.runtime_handoff import (
    HandoffSourceEvidence,
    SourceSessionWitness,
    SourceStopWitness,
)
from custos.core.runtime_handoff_flat import HandoffFlatWitness
from custos.engines.nautilus.account_observation import NativeAccountObservation
from custos.engines.nautilus.local_host import _account_from_factory, _require_direct_connection
from custos.engines.nautilus.native_runtime_artifact import measure_native_runtime_archive
from custos.engines.nautilus.production_handoff_chain import (
    FinalizedSessionObservation,
    observe_old_sessions_on_chain,
)
from custos.engines.nautilus.production_preflight import (
    _public_funds,
    _public_tip,
    _sessions,
    flat_public_account_digest,
    measure_installed_python_wheel,
    observe_readonly_account,
)
from custos.local.authorization import SignedLocalRunPermitV1
from custos.local.manifest import LocalRunManifestV1, parse_canonical_document, parse_local_manifest
from custos.local.prepared_handoff import PlatformHandoffTrustV1, verify_prepared_handoff_receipt
from custos.local.production_identity import (
    ProductionIdentity,
    open_production_registry,
    system_path,
)


def check_handoff_venue_observation(
    stop: SourceStopWitness,
    sessions: tuple[SourceSessionWitness, ...],
    native: NativeAccountObservation,
    public: dict[str, object],
    *,
    maximum_age: int,
    now: float,
) -> dict[str, object]:
    public_block = _public_tip(public, maximum_age=maximum_age, now=now)
    if (
        not native.account_source_healthy
        or not native.reconciliation_complete
        or native.session_key_address is not None
        or not 0 <= now - native.source_timestamp <= maximum_age
        or native.trading_covered_block < native.source_block
        or native.source_block < stop.trading_covered_block
        or public_block < stop.trading_covered_block
        or native.source_timestamp < stop.checkpoint.source_timestamp
        or cast(int, public["indexedThroughTimestamp"]) < stop.checkpoint.source_timestamp
    ):
        raise ValueError("handoff independent observation does not cover the source stop")
    _, reserved, queued_reservation = _public_funds(public)
    if (
        flat_public_account_digest(public) != native.account_material_keccak256
        or native.positions
        or native.pending_client_order_ids
        or native.venue_operation_intent_ids
        or native.locked_raw
        or native.queued_raw
        or native.queue_node_count
        or native.consumable_debt_raw
        or reserved
        or queued_reservation
    ):
        raise ValueError("handoff independent venue evidence is not flat and resolved")
    if not sessions:
        raise ValueError("handoff source session history is empty")
    addresses = {witness.session_address for witness in sessions}
    still_registered = addresses.intersection(_sessions(public))
    return {
        "status": "handoff_venue_checked",
        "venue_flat": True,
        "source_stop_block": stop.checkpoint.source_block,
        "venue_source_block": native.source_block,
        "public_source_block": public_block,
        "source_session_count": len(addresses),
        "old_sessions_absent_from_venue": not still_registered,
        "revocation_evidence": "venue_index_only",
    }


def _require_original_permit(
    source: HandoffSourceEvidence, manifest: LocalRunManifestV1, raw: bytes
) -> None:
    # The source lease already verified the operator signature before registering these bytes.
    permit = parse_canonical_document(raw, SignedLocalRunPermitV1).permit
    request = source.request
    if (
        hashlib.sha256(raw).hexdigest() != source.permit_digest
        or manifest.digest != permit.manifest_digest
        or permit.account_scope != request.account_scope
        or permit.run_id != request.source_run_id
        or permit.authorization_epoch != request.source_epoch
        or permit.control_registry_id != request.control_registry_id
        or request.source_control != "local"
    ):
        raise ValueError("handoff requires the original registered signed permit and manifest")


def export_handoff_source_boundary(
    profile: ProductionIdentity, manifest_bytes: bytes, permit_bytes: bytes
) -> bytes:
    measure_installed_python_wheel(profile.runner, "custos-runner", "custos")
    manifest = parse_local_manifest(manifest_bytes)
    account = manifest.account_identity
    registry = open_production_registry(profile, read_only=True)
    source = registry.read_handoff_source(account)
    _require_original_permit(source, manifest, permit_bytes)
    return registry.read_handoff_source_boundary(account, source)


def verify_production_prepared_handoff(
    profile: ProductionIdentity,
    *,
    manifest_bytes: bytes,
    permit_bytes: bytes,
    trust_bytes: bytes,
    receipt_bytes: bytes,
) -> dict[str, object]:
    trust = parse_canonical_document(trust_bytes, PlatformHandoffTrustV1)
    boundary = export_handoff_source_boundary(profile, manifest_bytes, permit_bytes)
    document = verify_prepared_handoff_receipt(
        receipt_bytes, trust, boundary, now=time.time_ns() // 1_000_000_000
    )
    return {
        "status": "handoff_prepared_receipt_verified",
        "transfer_id": str(document.target_descriptor.transfer_id),
        "target_deployment_instance_id": str(
            document.target_descriptor.target_deployment_instance_id
        ),
        "source_boundary_sha256": document.source_boundary_sha256,
        "target_descriptor_sha256": document.target_descriptor_sha256,
        "review_sha256": document.review_sha256,
        "deployment_spec_sha256": document.deployment_spec_sha256,
        "expires_at_unix": document.expires_at_unix,
        "execution_enabled": False,
    }


async def observe_handoff_venue(
    profile: ProductionIdentity,
    manifest_bytes: bytes,
    *,
    chain_check: bool = False,
    source_permit_bytes: bytes | None = None,
) -> dict[str, object]:
    from nautilus_trader.adapters.papertrade import PapertradeExecutionClientFactory

    _require_direct_connection()
    manifest = parse_local_manifest(manifest_bytes)
    account = _account_from_factory(PapertradeExecutionClientFactory(), manifest.account)
    record_flat = source_permit_bytes is not None
    if record_flat:
        measure_installed_python_wheel(profile.runner, "custos-runner", "custos")
    registry = open_production_registry(profile, read_only=not record_flat)
    source = registry.read_handoff_source(account)
    before = registry.observe(account)
    registration = before.registration
    if (
        source.request.source_run_id != manifest.run_id
        or before.lock_state != "free"
        or registration is None
        or registration.run_id != source.request.source_run_id
        or registration.authorization_epoch != source.request.source_epoch
        or registration.control_source != source.request.source_control
        or registration.phase != "retired"
        or registration.owner_id is not None
    ):
        raise ValueError("handoff requires the selected source to be fully stopped")
    if source_permit_bytes is not None:
        _require_original_permit(source, manifest, source_permit_bytes)
    engine = profile.nautilus
    await measure_native_runtime_archive(
        system_path(engine.path), archive_sha256=engine.sha256, distribution_version=engine.version
    )
    maximum_age = manifest.data_policy.max_account_age_seconds

    async def observe_chain(
        minimum_block: int, minimum_timestamp: int
    ) -> FinalizedSessionObservation:
        return await asyncio.to_thread(
            observe_old_sessions_on_chain,
            account,
            addresses={witness.session_address for witness in source.sessions},
            minimum_block=minimum_block,
            minimum_timestamp=minimum_timestamp,
            maximum_age=maximum_age,
        )

    chain = None
    if record_flat:
        chain = await observe_chain(
            source.stop.trading_covered_block, source.stop.checkpoint.source_timestamp
        )
        if not chain.old_sessions_absent:
            raise ValueError("handoff requires every old session to be absent on chain")
    native, public = await observe_readonly_account(account, maximum_age)
    if chain_check and not record_flat:
        check_handoff_venue_observation(
            source.stop, source.sessions, native, public, maximum_age=maximum_age, now=time.time()
        )
        chain = await observe_chain(
            max(native.trading_covered_block, cast(int, public["indexedThroughBlock"])),
            max(native.source_timestamp, cast(int, public["indexedThroughTimestamp"])),
        )
    if registry.observe(account) != before or registry.read_handoff_source(account) != source:
        raise ValueError("handoff source changed during the independent read")
    now = time.time()
    report = check_handoff_venue_observation(
        source.stop, source.sessions, native, public, maximum_age=maximum_age, now=now
    )
    if chain is not None:
        if not 0 <= now - chain.finalized_timestamp <= maximum_age:
            raise ValueError("handoff chain finalized block expired before publication")
        report.update(
            revocation_evidence="venue_and_finalized_chain",
            old_sessions_absent_from_chain=chain.old_sessions_absent,
            chain_finalized_block=chain.finalized_block,
            chain_finalized_block_hash=chain.finalized_block_hash,
            chain_finalized_timestamp=chain.finalized_timestamp,
        )
    if record_flat:
        if chain is None or report["old_sessions_absent_from_venue"] is not True:
            raise ValueError("handoff requires every old session to be absent at both sources")
        witness = HandoffFlatWitness(
            account_material_keccak256=native.account_material_keccak256,
            native_block=native.source_block,
            native_covered_block=native.trading_covered_block,
            native_timestamp=native.source_timestamp,
            public_block=cast(int, public["indexedThroughBlock"]),
            public_timestamp=cast(int, public["indexedThroughTimestamp"]),
            finalized_block=chain.finalized_block,
            finalized_block_hash=chain.finalized_block_hash,
            finalized_timestamp=chain.finalized_timestamp,
        )
        with registry.account_guard(account) as guard:
            recorded = guard.record_verified_flat(
                source, registration, witness, maximum_age=maximum_age
            )
        report.update(
            status="handoff_flat_verified", recorded_finalized_block=recorded.finalized_block
        )
    return {**report, "transfer_id": str(source.request.transfer_id)}
