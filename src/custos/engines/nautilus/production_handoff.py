"""Independently observe the venue after the original handoff source has stopped."""

from __future__ import annotations

import asyncio
import time
from typing import cast

from custos.core.runtime_handoff import SourceSessionWitness, SourceStopWitness
from custos.engines.nautilus.account_observation import NativeAccountObservation
from custos.engines.nautilus.local_host import _account_from_factory, _require_direct_connection
from custos.engines.nautilus.native_runtime_artifact import measure_native_runtime_archive
from custos.engines.nautilus.production_handoff_chain import observe_old_sessions_on_chain
from custos.engines.nautilus.production_preflight import (
    _public_funds,
    _public_tip,
    _sessions,
    flat_public_account_digest,
    observe_readonly_account,
)
from custos.local.manifest import parse_local_manifest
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


async def observe_handoff_venue(
    profile: ProductionIdentity, manifest_bytes: bytes, *, chain_check: bool = False
) -> dict[str, object]:
    from nautilus_trader.adapters.papertrade import PapertradeExecutionClientFactory

    _require_direct_connection()
    manifest = parse_local_manifest(manifest_bytes)
    account = _account_from_factory(PapertradeExecutionClientFactory(), manifest.account)
    registry = open_production_registry(profile, read_only=True)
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
    engine = profile.nautilus
    await measure_native_runtime_archive(
        system_path(engine.path), archive_sha256=engine.sha256, distribution_version=engine.version
    )
    maximum_age = manifest.data_policy.max_account_age_seconds
    native, public = await observe_readonly_account(account, maximum_age)
    chain = None
    if chain_check:
        check_handoff_venue_observation(
            source.stop, source.sessions, native, public, maximum_age=maximum_age, now=time.time()
        )
        chain = await asyncio.to_thread(
            observe_old_sessions_on_chain,
            account,
            addresses={witness.session_address for witness in source.sessions},
            minimum_block=max(
                native.trading_covered_block, cast(int, public["indexedThroughBlock"])
            ),
            minimum_timestamp=max(
                native.source_timestamp, cast(int, public["indexedThroughTimestamp"])
            ),
            maximum_age=maximum_age,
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
    return {**report, "transfer_id": str(source.request.transfer_id)}
