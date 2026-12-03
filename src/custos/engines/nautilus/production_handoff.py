"""Independently observe the venue after the original handoff source has stopped."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, cast
from uuid import UUID

from custos.core.platform_process_fence import PlatformProcessRegistry
from custos.core.platform_process_identity import PlatformProcessContext, papertrade_opening_account
from custos.core.runtime_authority import RuntimeAccountIdentity
from custos.core.runtime_handoff import (
    HandoffSourceEvidence,
    RuntimeHandoffConflict,
    SourceSessionWitness,
    SourceStopWitness,
)
from custos.core.runtime_handoff_commit import HandoffPreparedIdentity
from custos.core.runtime_handoff_flat import (
    OPENING_OBSERVATION_MAX_AGE_SECONDS,
    HandoffFlatWitness,
    PapertradeOpeningObservation,
    PapertradeRewardState,
    PapertradeSettlementCash,
)
from custos.core.runtime_return_commit import PlatformReturnCommitReceipt
from custos.engines.nautilus.account_observation import NativeAccountObservation
from custos.engines.nautilus.local_host import _account_from_factory, _require_direct_connection
from custos.engines.nautilus.native_runtime_artifact import measure_native_runtime_archive
from custos.engines.nautilus.production_handoff_chain import (
    FinalizedSessionObservation,
    observe_old_sessions_on_chain,
)
from custos.engines.nautilus.production_preflight import (
    _COLLATERAL_SCALE,
    _public_funds,
    _public_tip,
    _raw_uint,
    _sessions,
    flat_public_account_digest,
    measure_installed_python_wheel,
    observe_readonly_account,
)
from custos.local.authorization import SignedLocalRunPermitV1
from custos.local.handoff_commit_signing import (
    sign_handoff_commit,
    sign_opening_observation,
    sign_platform_return_source,
)
from custos.local.manifest import LocalRunManifestV1, parse_canonical_document, parse_local_manifest
from custos.local.platform_return_authorization import (
    PlatformReturnDocumentV1,
    read_signed_platform_return_document,
    verify_platform_return_authorization,
)
from custos.local.prepared_handoff import PlatformHandoffTrustV1, verify_prepared_handoff_receipt
from custos.local.production_identity import (
    ProductionIdentity,
    open_production_registry,
    system_path,
)
from custos.local.production_vault import read_production_handoff_principal

if TYPE_CHECKING:
    from custos.core.platform_papertrade_stop import PlatformPapertradeStopWitness
    from custos.core.runner_command_intake import VerifiedRunnerCommand
    from custos.core.runner_fact import RunnerStateStore
    from custos.core.runtime_account_guard import RuntimeAccountGuard
    from custos.local.authorization import LocalPermitAuthenticator


def check_handoff_venue_observation(
    stop: SourceStopWitness,
    sessions: tuple[SourceSessionWitness, ...],
    native: NativeAccountObservation,
    public: dict[str, object],
    *,
    maximum_age: int,
    now: float,
    expected_session: str | None = None,
) -> dict[str, object]:
    public_block = _public_tip(public, maximum_age=maximum_age, now=now)
    if (
        not native.account_source_healthy
        or not native.reconciliation_complete
        or native.session_key_address != expected_session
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


def export_signed_handoff_commit(
    profile: ProductionIdentity,
    *,
    manifest_bytes: bytes,
    permit_bytes: bytes,
    trust_bytes: bytes,
) -> bytes:
    measure_installed_python_wheel(profile.runner, "custos-runner", "custos")
    trust = parse_canonical_document(trust_bytes, PlatformHandoffTrustV1)
    manifest = parse_local_manifest(manifest_bytes)
    account = manifest.account_identity
    registry = open_production_registry(profile, read_only=True)
    source = registry.read_handoff_source(account)
    _require_original_permit(source, manifest, permit_bytes)
    receipt = registry.read_handoff_commit(account, expected_source=source)
    if receipt is None:
        raise ValueError("handoff ownership has not been committed")
    if (
        receipt.prepared.tenant_id != trust.tenant_id
        or receipt.prepared.target_runner_id != trust.runner_id
    ):
        raise ValueError("handoff ownership does not name the pinned platform runner")
    machine = read_production_handoff_principal(profile)
    return sign_handoff_commit(receipt, machine, issued_at_unix=time.time_ns() // 1_000_000_000)


async def export_signed_opening_observation(
    profile: ProductionIdentity,
    *,
    manifest_bytes: bytes,
    permit_bytes: bytes,
    trust_bytes: bytes,
) -> bytes:
    """Obtain evidence without requiring the still-held platform startup command."""
    from nautilus_trader.adapters.papertrade import PapertradeExecutionClientFactory

    _require_direct_connection()
    measure_installed_python_wheel(profile.runner, "custos-runner", "custos")
    trust = parse_canonical_document(trust_bytes, PlatformHandoffTrustV1)
    manifest = parse_local_manifest(manifest_bytes)
    account = _account_from_factory(PapertradeExecutionClientFactory(), manifest.account)
    registry = open_production_registry(profile)
    maximum_age = min(
        OPENING_OBSERVATION_MAX_AGE_SECONDS, manifest.data_policy.max_account_age_seconds
    )
    with registry.account_guard(account, require_registered=True) as guard:
        checkpoint = guard.prepare_handoff()
        source, committed = checkpoint.source, checkpoint.committed
        _require_original_permit(source, manifest, permit_bytes)
        if committed is None:
            raise ValueError("handoff ownership has not been committed")
        if (
            committed.prepared.tenant_id != trust.tenant_id
            or committed.prepared.target_runner_id != trust.runner_id
        ):
            raise ValueError("handoff ownership does not name the pinned platform runner")
        engine = profile.nautilus
        await measure_native_runtime_archive(
            system_path(engine.path),
            archive_sha256=engine.sha256,
            distribution_version=engine.version,
        )
        chain = await _observe_chain(
            account,
            source,
            committed.flat.finalized_block,
            committed.flat.finalized_timestamp,
            maximum_age,
        )
        if not chain.old_sessions_absent:
            raise ValueError("Papertrade opening found a previous session on chain")
        native, public = await observe_readonly_account(account, maximum_age, quiet_stdout=True)
        observation = check_opening_observation(
            source, committed.flat, native, public, chain, maximum_age=maximum_age
        )
        machine = read_production_handoff_principal(profile)
        guard.require_current_handoff(checkpoint)
        observation.flat.require_fresh(now=time.time(), maximum_age=maximum_age)
        return sign_opening_observation(
            committed,
            observation,
            machine,
            issued_at_unix=time.time_ns() // 1_000_000_000,
            maximum_age=maximum_age,
        )


async def _observe_chain(
    account: RuntimeAccountIdentity,
    source: HandoffSourceEvidence,
    minimum_block: int,
    minimum_timestamp: int,
    maximum_age: int,
    *,
    target_session: str | None = None,
) -> FinalizedSessionObservation:
    return await asyncio.to_thread(
        observe_old_sessions_on_chain,
        account,
        addresses={witness.session_address for witness in source.sessions},
        minimum_block=minimum_block,
        minimum_timestamp=minimum_timestamp,
        maximum_age=maximum_age,
        target_session=target_session,
    )


def _flat_witness(
    native: NativeAccountObservation, public: dict[str, object], chain: FinalizedSessionObservation
) -> HandoffFlatWitness:
    return HandoffFlatWitness(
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


async def observe_platform_return_venue(
    guard: RuntimeAccountGuard,
    platform: PlatformProcessRegistry,
    store: RunnerStateStore,
    context: PlatformProcessContext,
    stop: VerifiedRunnerCommand,
    *,
    maximum_age: int,
) -> tuple[PlatformPapertradeStopWitness, HandoffFlatWitness]:
    """Verify the retired server source against the venue under its account lock."""
    if type(maximum_age) is not int or maximum_age <= 0:
        raise ValueError("platform return observation age is invalid")
    _require_direct_connection()
    source = guard.verify_platform_return_source(platform, store, context, stop)
    account = papertrade_opening_account(context)
    checkpoint = source.flat.checkpoint
    chain = await asyncio.to_thread(
        observe_old_sessions_on_chain,
        account,
        addresses={checkpoint.session_address},
        minimum_block=source.flat.trading_covered_block,
        minimum_timestamp=source.stopped_at_unix,
        maximum_age=maximum_age,
    )
    if not chain.old_sessions_absent or chain.finalized_timestamp < source.stopped_at_unix:
        raise ValueError(
            "platform return requires finalized proof that the retired session is absent"
        )
    native, public = await observe_readonly_account(account, maximum_age, quiet_stdout=True)
    report = check_handoff_venue_observation(
        source.flat,
        (checkpoint,),
        native,
        public,
        maximum_age=maximum_age,
        now=time.time(),
    )
    if report["old_sessions_absent_from_venue"] is not True:
        raise ValueError("platform return requires session revocation in the venue index")
    witness = _flat_witness(native, public, chain)
    witness.require_stop(source.flat)
    if guard.verify_platform_return_source(platform, store, context, stop) != source:
        raise ValueError("platform return source changed during venue observation")
    witness.require_fresh(now=time.time(), maximum_age=maximum_age)
    return source, witness


async def export_signed_platform_return_source(
    profile: ProductionIdentity,
    guard: RuntimeAccountGuard,
    platform: PlatformProcessRegistry,
    store: RunnerStateStore,
    context: PlatformProcessContext,
    stop: VerifiedRunnerCommand,
) -> bytes:
    """Export the observed retired source under the protected Runner identity."""
    measure_installed_python_wheel(profile.runner, "custos-runner", "custos")
    engine = profile.nautilus
    await measure_native_runtime_archive(
        system_path(engine.path),
        archive_sha256=engine.sha256,
        distribution_version=engine.version,
    )
    original = guard.verify_platform_handoff_opening(context)
    maximum_age = OPENING_OBSERVATION_MAX_AGE_SECONDS
    source, flat = await observe_platform_return_venue(
        guard, platform, store, context, stop, maximum_age=maximum_age
    )
    machine = read_production_handoff_principal(profile)
    if guard.verify_platform_return_source(platform, store, context, stop) != source:
        raise ValueError("platform return source changed before attestation")
    return sign_platform_return_source(
        original,
        source,
        flat,
        machine,
        issued_at_unix=time.time_ns() // 1_000_000_000,
        maximum_age=maximum_age,
    )


async def prepare_platform_return(
    guard: RuntimeAccountGuard,
    platform: PlatformProcessRegistry,
    store: RunnerStateStore,
    context: PlatformProcessContext,
    stop: VerifiedRunnerCommand,
    *,
    authorization: bytes,
    trust: PlatformHandoffTrustV1,
    authenticator: LocalPermitAuthenticator,
    target_manifest: bytes,
    target_permit: bytes,
) -> tuple[PlatformReturnDocumentV1, PlatformPapertradeStopWitness, HandoffFlatWitness]:
    """Prepare both approvals and fresh venue evidence under the caller's account lock."""
    original = guard.verify_platform_handoff_opening(context)
    source = guard.verify_platform_return_source(platform, store, context, stop)
    verify = partial(
        verify_platform_return_authorization,
        authorization,
        trust,
        account=papertrade_opening_account(context),
        original=original,
        authenticator=authenticator,
        target_manifest=target_manifest,
        target_permit=target_permit,
    )
    verify(source=source, now=datetime.now(UTC))
    manifest = parse_local_manifest(target_manifest)
    maximum_age = min(
        OPENING_OBSERVATION_MAX_AGE_SECONDS, manifest.data_policy.max_account_age_seconds
    )
    source, flat = await observe_platform_return_venue(
        guard, platform, store, context, stop, maximum_age=maximum_age
    )
    document = verify(source=source, now=datetime.now(UTC))
    flat.require_fresh(now=time.time(), maximum_age=maximum_age)
    return document, source, flat


async def commit_platform_return(
    guard: RuntimeAccountGuard,
    platform: PlatformProcessRegistry,
    store: RunnerStateStore,
    context: PlatformProcessContext,
    stop: VerifiedRunnerCommand,
    *,
    authorization: bytes,
    trust: PlatformHandoffTrustV1,
    authenticator: LocalPermitAuthenticator,
    target_manifest: bytes,
    target_permit: bytes,
) -> PlatformReturnCommitReceipt:
    """Revalidate the signed return and replace ownership under the same account lock."""
    document = read_signed_platform_return_document(authorization, trust)
    authorization_digest = hashlib.sha256(authorization).hexdigest()
    prior = guard.read_platform_return(document.return_transfer_id)
    if prior is not None:
        _require_exact_return_retry(
            prior, document, authorization_digest, target_manifest, target_permit
        )
        if document.source.deployment_instance_id != context.authority.deployment_instance_id:
            raise RuntimeHandoffConflict("platform return retry does not match the stored receipt")
        return prior

    checkpoint = guard.prepare_handoff()
    original = checkpoint.committed
    if original is None:
        raise RuntimeHandoffConflict("platform return requires a committed outbound handoff")
    document, source, flat = await prepare_platform_return(
        guard,
        platform,
        store,
        context,
        stop,
        authorization=authorization,
        trust=trust,
        authenticator=authenticator,
        target_manifest=target_manifest,
        target_permit=target_permit,
    )
    manifest = parse_local_manifest(target_manifest)
    maximum_age = min(
        OPENING_OBSERVATION_MAX_AGE_SECONDS, manifest.data_policy.max_account_age_seconds
    )

    def revalidate() -> None:
        if guard.verify_platform_return_source(platform, store, context, stop) != source:
            raise RuntimeHandoffConflict("platform return source changed before commit")
        verify_platform_return_authorization(
            authorization,
            trust,
            account=manifest.account_identity,
            original=original,
            source=source,
            authenticator=authenticator,
            target_manifest=target_manifest,
            target_permit=target_permit,
            now=datetime.now(UTC),
        )

    receipt = PlatformReturnCommitReceipt(
        document, authorization_digest, source, flat, time.time_ns() // 1_000_000_000
    )
    return guard.commit_platform_return(
        checkpoint, receipt, revalidate=revalidate, maximum_age=maximum_age
    )


def _require_exact_return_retry(
    prior: PlatformReturnCommitReceipt,
    document: PlatformReturnDocumentV1,
    authorization_digest: str,
    target_manifest: bytes,
    target_permit: bytes,
) -> None:
    if (
        prior.authorization_sha256 != authorization_digest
        or prior.authorization != document
        or document.target.manifest_sha256 != hashlib.sha256(target_manifest).hexdigest()
        or document.target.permit_sha256 != hashlib.sha256(target_permit).hexdigest()
    ):
        raise RuntimeHandoffConflict("platform return retry does not match the stored receipt")


@contextmanager
def _registered_platform_return_state(instance: UUID, trust: PlatformHandoffTrustV1):
    platform = PlatformProcessRegistry.open_machine_authority(read_only=True)
    if platform is None:
        raise ValueError("production platform authority registry is not configured")
    try:
        store = platform.open_papertrade_return_reader(
            instance, tenant_id=trust.tenant_id, runner_id=trust.runner_id
        )
        context, stop = store.load_papertrade_return_commands(instance)
        yield platform, store, context, stop
    finally:
        platform.close()


async def export_production_platform_return_source(
    profile: ProductionIdentity,
    *,
    deployment_instance_id: UUID,
    manifest_bytes: bytes,
    trust_bytes: bytes,
) -> bytes:
    manifest = parse_local_manifest(manifest_bytes)
    trust = parse_canonical_document(trust_bytes, PlatformHandoffTrustV1)
    registry = open_production_registry(profile)
    with registry.account_guard(manifest.account_identity, require_registered=True) as guard:
        with _registered_platform_return_state(deployment_instance_id, trust) as (
            platform,
            store,
            context,
            stop,
        ):
            return await export_signed_platform_return_source(
                profile, guard, platform, store, context, stop
            )


async def commit_production_platform_return(
    profile: ProductionIdentity,
    *,
    manifest_bytes: bytes,
    permit_bytes: bytes,
    trust_bytes: bytes,
    authorization_bytes: bytes,
) -> dict[str, object]:
    measure_installed_python_wheel(profile.runner, "custos-runner", "custos")
    manifest = parse_local_manifest(manifest_bytes)
    trust = parse_canonical_document(trust_bytes, PlatformHandoffTrustV1)
    document = read_signed_platform_return_document(authorization_bytes, trust)
    retained = open_production_registry(profile, read_only=True).read_platform_return(
        manifest.account_identity, document.return_transfer_id
    )
    if retained is not None:
        _require_exact_return_retry(
            retained,
            document,
            hashlib.sha256(authorization_bytes).hexdigest(),
            manifest_bytes,
            permit_bytes,
        )
        return _platform_return_report(retained)

    engine = profile.nautilus
    await measure_native_runtime_archive(
        system_path(engine.path),
        archive_sha256=engine.sha256,
        distribution_version=engine.version,
    )
    registry = open_production_registry(profile)
    with registry.account_guard(manifest.account_identity, require_registered=True) as guard:
        with _registered_platform_return_state(document.source.deployment_instance_id, trust) as (
            platform,
            store,
            context,
            stop,
        ):
            receipt = await commit_platform_return(
                guard,
                platform,
                store,
                context,
                stop,
                authorization=authorization_bytes,
                trust=trust,
                authenticator=profile.authenticator(),
                target_manifest=manifest_bytes,
                target_permit=permit_bytes,
            )
    return _platform_return_report(receipt)


def _platform_return_report(receipt: PlatformReturnCommitReceipt) -> dict[str, object]:
    document = receipt.authorization
    return {
        "status": "platform_return_committed",
        "return_transfer_id": str(document.return_transfer_id),
        "run_id": str(document.target.run_id),
        "authorization_epoch": document.target.authorization_epoch,
        "receipt_sha256": hashlib.sha256(receipt.canonical_payload().encode()).hexdigest(),
        "execution_enabled": False,
    }


def check_opening_observation(
    source: HandoffSourceEvidence,
    previous: HandoffFlatWitness,
    native: NativeAccountObservation,
    public: dict[str, object],
    chain: FinalizedSessionObservation,
    *,
    maximum_age: int,
    expected_session: str | None = None,
) -> PapertradeOpeningObservation:
    report = check_handoff_venue_observation(
        source.stop,
        source.sessions,
        native,
        public,
        maximum_age=maximum_age,
        now=time.time(),
        expected_session=expected_session,
    )
    if report["old_sessions_absent_from_venue"] is not True or not chain.old_sessions_absent:
        raise ValueError("Papertrade opening found a previous session")
    witness = _flat_witness(native, public, chain)
    witness.require_source(source)
    witness.require_not_behind(previous)
    return PapertradeOpeningObservation(witness, _settlement_cash(native, public))


def _settlement_cash(
    native: NativeAccountObservation, public: dict[str, object]
) -> PapertradeSettlementCash:
    available, reserved, reserved_queued = _public_funds(public)
    if (
        native.balance_raw != available
        or _raw_uint(public.get("balance")) != available
        or reserved
        or reserved_queued
        or any(_raw_uint(public.get(key)) for key in ("queued", "locked", "consumableDebt"))
        or type(public.get("queueNodeCount")) is not int
        or public["queueNodeCount"] != 0
    ):
        raise ValueError("Papertrade opening settlement cash differs from the flat venue account")
    rewards = public.get("paper")
    if not isinstance(rewards, dict) or set(rewards) != {
        "balance",
        "staked",
        "pendingBase",
        "rewardDebt",
    }:
        raise ValueError("Papertrade opening reward accounting is unavailable")
    whole, fraction = divmod(available, _COLLATERAL_SCALE)
    amount = f"{whole}.{fraction:018d}".rstrip("0") if fraction else str(whole)
    return PapertradeSettlementCash(
        amount=amount,
        native_journal_id=str(native.journal.store_id),
        native_checkpoint_revision=native.checkpoint_revision,
        native_account_snapshot_keccak256=native.account_snapshot_keccak256,
        paper=PapertradeRewardState(
            balance=rewards["balance"],
            staked=rewards["staked"],
            pending_base=rewards["pendingBase"],
            reward_debt=rewards["rewardDebt"],
        ),
    )


async def commit_production_handoff(
    profile: ProductionIdentity,
    *,
    manifest_bytes: bytes,
    permit_bytes: bytes,
    trust_bytes: bytes,
    receipt_bytes: bytes,
) -> dict[str, object]:
    from nautilus_trader.adapters.papertrade import PapertradeExecutionClientFactory

    _require_direct_connection()
    measure_installed_python_wheel(profile.runner, "custos-runner", "custos")
    trust = parse_canonical_document(trust_bytes, PlatformHandoffTrustV1)
    manifest = parse_local_manifest(manifest_bytes)
    account = _account_from_factory(PapertradeExecutionClientFactory(), manifest.account)
    registry = open_production_registry(profile)
    receipt_digest = hashlib.sha256(receipt_bytes).hexdigest()
    maximum_age = manifest.data_policy.max_account_age_seconds

    # The same original account lock spans historical validation, independent
    # venue observations, and the final SQLite compare-and-write.
    with registry.account_guard(account) as guard:
        checkpoint = guard.prepare_handoff()
        source = checkpoint.source
        _require_original_permit(source, manifest, permit_bytes)
        committed = checkpoint.committed
        if committed is not None:
            if (
                committed.prepared.prepared_receipt_sha256 != receipt_digest
                or committed.prepared.tenant_id != trust.tenant_id
                or committed.prepared.target_runner_id != trust.runner_id
            ):
                raise ValueError("handoff is committed to another prepared receipt")
        else:
            document = verify_prepared_handoff_receipt(
                receipt_bytes, trust, checkpoint.boundary, now=time.time_ns() // 1_000_000_000
            )
            engine = profile.nautilus
            await measure_native_runtime_archive(
                system_path(engine.path),
                archive_sha256=engine.sha256,
                distribution_version=engine.version,
            )
            chain = await _observe_chain(
                account,
                source,
                checkpoint.recorded_flat.finalized_block,
                checkpoint.recorded_flat.finalized_timestamp,
                maximum_age,
            )
            if not chain.old_sessions_absent:
                raise ValueError("handoff requires every old session to be absent on chain")
            native, public = await observe_readonly_account(account, maximum_age)
            report = check_handoff_venue_observation(
                source.stop,
                source.sessions,
                native,
                public,
                maximum_age=maximum_age,
                now=time.time(),
            )
            if report["old_sessions_absent_from_venue"] is not True:
                raise ValueError("handoff requires every old session to be absent from the venue")
            witness = _flat_witness(native, public, chain)
            committed = guard.commit_handoff(
                checkpoint,
                HandoffPreparedIdentity(
                    tenant_id=trust.tenant_id,
                    target_runner_id=trust.runner_id,
                    promotion_id=document.promotion_id,
                    deployment_spec_id=document.deployment_spec_id,
                    deployment_spec_sha256=document.deployment_spec_sha256,
                    review_sha256=document.review_sha256,
                    source_boundary_sha256=document.source_boundary_sha256,
                    prepared_receipt_sha256=receipt_digest,
                    issued_at_unix=document.issued_at_unix,
                    expires_at_unix=document.expires_at_unix,
                ),
                witness,
                maximum_age=maximum_age,
            )
    return {
        "status": "handoff_control_committed",
        "receipt": json.loads(committed.canonical_payload()),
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

    chain = None
    if record_flat:
        chain = await _observe_chain(
            account,
            source,
            source.stop.trading_covered_block,
            source.stop.checkpoint.source_timestamp,
            maximum_age,
        )
        if not chain.old_sessions_absent:
            raise ValueError("handoff requires every old session to be absent on chain")
    native, public = await observe_readonly_account(account, maximum_age)
    if chain_check and not record_flat:
        check_handoff_venue_observation(
            source.stop, source.sessions, native, public, maximum_age=maximum_age, now=time.time()
        )
        chain = await _observe_chain(
            account,
            source,
            max(native.trading_covered_block, cast(int, public["indexedThroughBlock"])),
            max(native.source_timestamp, cast(int, public["indexedThroughTimestamp"])),
            maximum_age,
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
        witness = _flat_witness(native, public, chain)
        with registry.account_guard(account) as guard:
            recorded = guard.record_verified_flat(
                source, registration, witness, maximum_age=maximum_age
            )
        report.update(
            status="handoff_flat_verified", recorded_finalized_block=recorded.finalized_block
        )
    return {**report, "transfer_id": str(source.request.transfer_id)}
