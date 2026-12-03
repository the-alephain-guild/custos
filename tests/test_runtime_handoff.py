"""Durable drain ownership and retry behavior for a dedicated venue account."""

import asyncio
import sqlite3
import threading
from dataclasses import asdict, replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from custos.core.engine_protocol import EngineLifecycleAuthority
from custos.core.local_runtime_state import RuntimeAuthorityRegistry
from custos.core.native_runtime_bundle import PAPERTRADE_HOLD_PROFILE_ID
from custos.core.platform_process_identity import PlatformProcessContext, canonical_platform_bytes
from custos.core.runtime_authority import (
    RuntimeAccountOccupied,
    RuntimeAuthorityError,
    RuntimeFenceStale,
    RuntimeStorageUnavailable,
)
from tests.test_local_production_preflight import flat_wallet as flat_wallet
from tests.test_local_runtime_state import probe, stores
from tests.test_runtime_authority import account


@pytest.fixture
def running(tmp_path):
    from custos.core.runtime_handoff import RuntimeHandoffRequest

    registry = RuntimeAuthorityRegistry.initialize(tmp_path / "control", identity_probe=probe)
    original = stores(tmp_path / "run")
    arguments = dict(
        run_id=uuid4(), permit_digest="a" * 64, expected_authorization_epoch=0, stores=original
    )
    with registry.claim(account(), **arguments) as lease:
        request = RuntimeHandoffRequest(
            transfer_id=uuid4(),
            control_registry_id=registry.registry_id,
            account_scope=account().scope_digest,
            source_run_id=lease.fence.run_id,
            source_control="local",
            source_epoch=1,
            target_run_id=uuid4(),
            target_control="platform",
            target_descriptor_sha256="b" * 64,
        )
        yield registry, lease, request, arguments


def test_begin_persists_exact_request_and_blocks_only_increases(running):
    registry, lease, request, _ = running
    calls = []
    assert lease.begin_handoff_drain(request, freeze=lambda: calls.append(True)) == request
    assert calls == [True]
    assert lease.begin_handoff_drain(request, freeze=lambda: calls.append(True)) == request
    assert calls == [True, True]
    assert registry.read_handoff(account()) == request
    with pytest.raises(RuntimeAuthorityError, match="handoff draining"):
        lease.assert_increase_allowed()
    lease.assert_control_current()
    with pytest.raises(RuntimeAuthorityError, match="handoff conflicts"):
        lease.begin_handoff_drain(
            replace(request, target_run_id=uuid4()), freeze=lambda: calls.append(True)
        )
    assert calls == [True, True]
    assert registry.read_handoff(account()) == request


def test_drain_survives_reopen_and_does_not_allow_new_run_after_retire(running):
    registry, lease, request, arguments = running
    lease.begin_handoff_drain(request, freeze=lambda: None)
    lease.close()
    registry = RuntimeAuthorityRegistry.open(registry.root, identity_probe=probe)
    with registry.claim(account(), **(arguments | {"expected_authorization_epoch": 1})) as resumed:
        assert resumed.fence.authorization_epoch == 1
        assert resumed.fence.process_generation == 2
        assert resumed.pending_handoff() == request
        with pytest.raises(RuntimeAuthorityError, match="handoff draining"):
            resumed.assert_increase_allowed()
        resumed.retire()
    with pytest.raises(RuntimeAuthorityError, match="handoff draining"):
        registry.claim(
            account(),
            **(
                arguments
                | {
                    "run_id": uuid4(),
                    "permit_digest": "c" * 64,
                    "expected_authorization_epoch": 1,
                }
            ),
        )
    assert registry.read_handoff(account()) == request


def test_wrong_ownership_and_failed_freeze_cannot_persist_drain(running):
    registry, lease, request, _ = running
    with pytest.raises(RuntimeFenceStale):
        lease.begin_handoff_drain(
            replace(request, source_epoch=2), freeze=lambda: pytest.fail("wrong owner froze Native")
        )

    def failed_freeze():
        raise RuntimeError("fixture freeze failed")

    with pytest.raises(RuntimeError, match="freeze failed"):
        lease.begin_handoff_drain(request, freeze=failed_freeze)
    assert registry.read_handoff(account()) is None
    lease.assert_increase_allowed()


def test_reused_transfer_id_cannot_freeze_another_account(running):
    registry, lease, request, arguments = running
    lease.begin_handoff_drain(request, freeze=lambda: None)
    other = replace(account(), wallet_address="0x" + "3" * 40)
    run_id = uuid4()
    with registry.claim(
        other, **(arguments | {"run_id": run_id, "stores": stores(registry.root.parent / "other")})
    ) as owner:
        wrong = replace(request, account_scope=other.scope_digest, source_run_id=run_id)
        with pytest.raises(RuntimeAuthorityError, match="transfer ID"):
            owner.begin_handoff_drain(wrong, freeze=lambda: pytest.fail("other account froze"))
        owner.assert_increase_allowed()


def test_registry_upgrade_and_record_roll_back_together(running, monkeypatch):
    from custos.core import local_runtime_state

    registry, lease, request, _ = running
    persist = local_runtime_state.persist_drain
    freezes = []

    def interrupted(connection, candidate):
        persist(connection, candidate)
        raise RuntimeError("fixture interrupted before commit")

    monkeypatch.setattr(local_runtime_state, "persist_drain", interrupted)
    with pytest.raises(RuntimeError, match="interrupted before commit"):
        lease.begin_handoff_drain(request, freeze=lambda: freezes.append(True))
    with sqlite3.connect(registry.path) as connection:
        assert connection.execute("SELECT schema_version FROM registry_meta").fetchone()[0] == 1
        assert (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='runtime_handoff'"
            ).fetchone()
            is None
        )
    assert freezes == [True]
    assert registry.read_handoff(account()) is None


def session_witness(lease, address_suffix="1"):
    from custos.core.runtime_handoff import SourceSessionWitness

    return SourceSessionWitness(
        session_address="0x" + address_suffix * 40,
        journal_id=lease.journal_store.store_id,
        checkpoint_revision=9,
        account_snapshot_keccak256="0x" + "b" * 64,
        source_block=100,
        source_timestamp=200,
    )


def test_review_after_recovery_retains_both_selected_addresses(running):
    registry, lease, request, arguments = running
    first = session_witness(lease)
    lease.record_source_session(first)
    lease.record_source_session(first)
    with pytest.raises(RuntimeAuthorityError, match="session conflicts"):
        lease.record_source_session(session_witness(lease, "2"))
    lease.begin_handoff_drain(request, freeze=lambda: None)
    with pytest.raises(RuntimeAuthorityError, match="retired"):
        registry.read_handoff_source_sessions(account())
    lease.close()
    with registry.claim(account(), **(arguments | {"expected_authorization_epoch": 1})) as resumed:
        rotated = session_witness(resumed, "2")
        resumed.record_source_session(rotated)
        resumed.retire()
    assert registry.read_handoff_source_sessions(account()) == (first, rotated)


@pytest.mark.parametrize("record_first", [True, False])
def test_gaps_cannot_form_complete_source_session_history(running, record_first):
    registry, lease, request, arguments = running
    if record_first:
        lease.record_source_session(session_witness(lease))
    lease.begin_handoff_drain(request, freeze=lambda: None)
    lease.close()
    arguments["expected_authorization_epoch"] = 1
    with registry.claim(account(), **arguments):
        pass
    with registry.claim(account(), **arguments) as resumed:
        resumed.record_source_session(session_witness(resumed, "2"))
        resumed.retire()
    with pytest.raises(RuntimeStorageUnavailable, match="session history is incomplete"):
        registry.read_handoff_source_sessions(account())


def test_session_must_name_the_held_journal_and_observed_floor(running):
    _, lease, _, _ = running
    witness = session_witness(lease)
    with pytest.raises(RuntimeAuthorityError, match="held journal"):
        lease.record_source_session(replace(witness, journal_id=uuid4()))
    with pytest.raises(RuntimeAuthorityError, match="journal revision"):
        lease.record_source_session(replace(witness, checkpoint_revision=10))


def test_retirement_atomically_binds_the_source_stop_and_session_history(running):
    from custos.core.runtime_handoff import SourceStopWitness

    registry, lease, request, _ = running
    selected = session_witness(lease)
    lease.record_source_session(selected)
    stopped = SourceStopWitness(
        checkpoint=replace(selected, source_block=103, source_timestamp=205),
        trading_covered_block=104,
    )
    with pytest.raises(RuntimeAuthorityError, match="pending handoff"):
        lease.retire(handoff_stop=stopped)
    lease.begin_handoff_drain(request, freeze=lambda: None)
    with pytest.raises(RuntimeAuthorityError, match="selected session"):
        lease.retire(handoff_stop=replace(stopped, checkpoint=session_witness(lease, "2")))
    lease.assert_control_current()
    lease.retire(handoff_stop=stopped)
    with pytest.raises(RuntimeAuthorityError, match="retired"):
        registry.read_handoff_source(account())
    lease.close()
    proof = registry.read_handoff_source(account())
    assert proof.request == request
    assert proof.stop == stopped and proof.sessions == (selected,)


def test_legacy_retirement_without_stop_witness_cannot_anchor_venue_proof(running):
    registry, lease, request, _ = running
    lease.record_source_session(session_witness(lease))
    lease.begin_handoff_drain(request, freeze=lambda: None)
    lease.retire()
    lease.close()
    with pytest.raises(RuntimeStorageUnavailable, match="stop witness"):
        registry.read_handoff_source(account())


@pytest.fixture
def retired_handoff(running):
    from custos.core.runtime_handoff import SourceStopWitness

    registry, lease, request, _ = running
    selected = session_witness(lease)
    lease.record_source_session(selected)
    lease.begin_handoff_drain(request, freeze=lambda: None)
    lease.retire(
        handoff_stop=SourceStopWitness(
            checkpoint=replace(selected, source_block=103, source_timestamp=205),
            trading_covered_block=104,
        )
    )
    lease.close()
    return registry


def flat_witness():
    from custos.core.runtime_handoff_flat import HandoffFlatWitness

    return HandoffFlatWitness(
        account_material_keccak256="0x" + "c" * 64,
        native_block=107,
        native_covered_block=107,
        native_timestamp=208,
        public_block=108,
        public_timestamp=209,
        finalized_block=106,
        finalized_block_hash="0x" + "d" * 64,
        finalized_timestamp=207,
    )


def test_verified_flat_records_the_first_witness_without_granting_ownership(
    retired_handoff, monkeypatch
):
    registry = retired_handoff
    owner = account()
    source = registry.read_handoff_source(owner)
    registration = registry.read(owner)
    witness = flat_witness()
    monkeypatch.setattr("custos.core.local_runtime_state.time.time", lambda: 210)
    assert registry.read_handoff_flat(owner) is None
    with registry.account_guard(owner) as guard:
        assert guard.record_verified_flat(source, registration, witness, maximum_age=15) == witness
    later = replace(witness, finalized_block=107, finalized_timestamp=208)
    with registry.account_guard(owner) as guard:
        assert guard.record_verified_flat(source, registration, later, maximum_age=15) == witness

    reopened = RuntimeAuthorityRegistry.open(registry.root, identity_probe=probe, read_only=True)
    assert reopened.read_handoff_flat(owner) == witness
    assert reopened.read(owner) == registration
    assert reopened.read_handoff_source(owner) == source


@pytest.mark.parametrize(
    "fault", ["changed_source", "changed_generation", "changed_permit", "stale", "before_stop"]
)
def test_flat_confirmation_refuses_changed_or_stale_evidence(retired_handoff, monkeypatch, fault):
    registry = retired_handoff
    owner = account()
    source = registry.read_handoff_source(owner)
    registration = registry.read(owner)
    witness = flat_witness()
    if fault == "changed_source":
        source = replace(source, request=replace(source.request, target_run_id=uuid4()))
    elif fault == "changed_permit":
        source = replace(source, permit_digest="b" * 64)
    elif fault == "changed_generation":
        registration = replace(registration, process_generation=registration.process_generation + 1)
    elif fault == "before_stop":
        witness = replace(witness, finalized_block=103)
    monkeypatch.setattr(
        "custos.core.local_runtime_state.time.time", lambda: 228 if fault == "stale" else 210
    )
    with registry.account_guard(owner) as guard:
        with pytest.raises(RuntimeAuthorityError, match="handoff"):
            guard.record_verified_flat(source, registration, witness, maximum_age=15)
    assert registry.read_handoff_flat(owner) is None
    with sqlite3.connect(registry.path) as connection:
        assert connection.execute("SELECT schema_version FROM registry_meta").fetchone()[0] == 4


@pytest.mark.parametrize(
    "change",
    [
        {"native_block": 105},
        {"public_block": 105},
        {"native_timestamp": 206},
        {"public_timestamp": 206},
    ],
)
def test_flat_witness_requires_both_venue_sources_to_cover_finalized_absence(change):
    with pytest.raises(RuntimeAuthorityError, match="flat witness is invalid"):
        replace(flat_witness(), **change)


def test_stored_flat_witness_must_match_original_record(retired_handoff, monkeypatch):
    registry = retired_handoff
    owner = account()
    source = registry.read_handoff_source(owner)
    registration = registry.read(owner)
    monkeypatch.setattr("custos.core.local_runtime_state.time.time", lambda: 210)
    with registry.account_guard(owner) as guard:
        guard.record_verified_flat(source, registration, flat_witness(), maximum_age=15)
    with sqlite3.connect(registry.path) as connection:
        connection.execute("UPDATE runtime_handoff_flat SET witness_sha256=?", ("c" * 64,))
    with pytest.raises(RuntimeStorageUnavailable, match="handoff flat"):
        registry.read_handoff_flat(owner)


def test_flat_write_rolls_back_if_the_held_lock_is_replaced(retired_handoff, monkeypatch):
    from custos.core import local_runtime_state

    registry = retired_handoff
    owner = account()
    source = registry.read_handoff_source(owner)
    registration = registry.read(owner)
    persist = local_runtime_state.persist_flat_witness
    lock = registry.root / f"{owner.scope_digest}.lock"

    def replace_lock_after_write(*args):
        witness = persist(*args)
        lock.rename(lock.with_suffix(".original"))
        lock.touch(mode=0o600)
        return witness

    monkeypatch.setattr(local_runtime_state, "persist_flat_witness", replace_lock_after_write)
    monkeypatch.setattr("custos.core.local_runtime_state.time.time", lambda: 210)
    with registry.account_guard(owner) as guard:
        with pytest.raises(RuntimeStorageUnavailable, match="no longer names the held file"):
            guard.record_verified_flat(source, registration, flat_witness(), maximum_age=15)
    assert registry.read_handoff_flat(owner) is None
    with sqlite3.connect(registry.path) as connection:
        assert connection.execute("SELECT schema_version FROM registry_meta").fetchone()[0] == 4
    assert registry.read(owner) == registration


def test_source_boundary_produces_the_shared_canonical_vector():
    from pathlib import Path
    from uuid import UUID

    from custos.core.runtime_handoff import (
        HandoffSourceEvidence,
        RuntimeHandoffRequest,
        SourceSessionWitness,
        SourceStopWitness,
    )
    from custos.core.runtime_handoff_flat import export_source_boundary

    owner = account()
    source = RuntimeHandoffRequest(
        transfer_id=UUID("11111111-1111-4111-8111-111111111111"),
        control_registry_id=UUID("22222222-2222-4222-8222-222222222222"),
        account_scope=owner.scope_digest,
        source_run_id=UUID("33333333-3333-4333-8333-333333333333"),
        source_control="local",
        source_epoch=1,
        target_run_id=UUID("44444444-4444-4444-8444-444444444444"),
        target_control="platform",
        target_descriptor_sha256="b" * 64,
    )
    selected = SourceSessionWitness(
        session_address="0x" + "2" * 40,
        journal_id=UUID("55555555-5555-4555-8555-555555555555"),
        checkpoint_revision=9,
        account_snapshot_keccak256="0x" + "b" * 64,
        source_block=100,
        source_timestamp=200,
    )
    stop = SourceStopWitness(
        checkpoint=replace(selected, source_block=103, source_timestamp=205),
        trading_covered_block=104,
    )
    evidence = HandoffSourceEvidence(source, stop, (selected,), "a" * 64)
    actual = export_source_boundary(owner, evidence, 1, flat_witness())
    expected = Path(__file__).with_name("fixtures") / "runtime_handoff_source_boundary_v1.json"
    assert actual == expected.read_bytes()
    assert selected.session_address.encode() not in actual
    assert evidence.permit_digest.encode() not in actual


def test_boundary_read_requires_a_recorded_witness_and_original_free_lock(
    retired_handoff, monkeypatch
):
    import json

    registry = retired_handoff
    owner = account()
    source = registry.read_handoff_source(owner)
    registration = registry.read(owner)
    readonly = RuntimeAuthorityRegistry.open(registry.root, identity_probe=probe, read_only=True)
    with pytest.raises(RuntimeAuthorityError, match="flat witness"):
        readonly.read_handoff_source_boundary(owner, source)
    monkeypatch.setattr("custos.core.local_runtime_state.time.time", lambda: 210)
    with registry.account_guard(owner) as guard:
        guard.record_verified_flat(source, registration, flat_witness(), maximum_age=15)
        with pytest.raises(RuntimeAuthorityError, match="free"):
            readonly.read_handoff_source_boundary(owner, source)
    raw = readonly.read_handoff_source_boundary(owner, source)
    result = json.loads(raw)
    assert result["request"]["transfer_id"] == str(source.request.transfer_id)
    assert result["source_process_generation"] == registration.process_generation
    assert result["flat"]["finalized_block"] == flat_witness().finalized_block
    with pytest.raises(RuntimeFenceStale, match="source changed"):
        readonly.read_handoff_source_boundary(owner, replace(source, permit_digest="c" * 64))
    assert readonly.read(owner) == registration


def test_preparing_handoff_under_account_guard_requires_recorded_flat(retired_handoff):
    with retired_handoff.account_guard(account()) as guard:
        with pytest.raises(RuntimeAuthorityError, match="recorded flat witness"):
            guard.prepare_handoff()


@pytest.fixture
def commitment_material(retired_handoff, monkeypatch):
    import hashlib

    from custos.core.runtime_handoff_commit import HandoffPreparedIdentity

    registry = retired_handoff
    owner = account()
    source = registry.read_handoff_source(owner)
    registration = registry.read(owner)
    monkeypatch.setattr("custos.core.local_runtime_state.time.time", lambda: 210)
    with registry.account_guard(owner) as guard:
        guard.record_verified_flat(source, registration, flat_witness(), maximum_age=15)
    prepared = HandoffPreparedIdentity(
        tenant_id="test-platform",
        target_runner_id=uuid4(),
        promotion_id=uuid4(),
        deployment_spec_id=uuid4(),
        deployment_spec_sha256="1" * 64,
        review_sha256="2" * 64,
        source_boundary_sha256=hashlib.sha256(
            registry.read_handoff_source_boundary(owner, source)
        ).hexdigest(),
        prepared_receipt_sha256="3" * 64,
        issued_at_unix=206,
        expires_at_unix=215,
    )
    return registry, owner, prepared, registration


def platform_opening_context(owner, request, prepared):
    authority = EngineLifecycleAuthority(
        deployment_instance_id=request.target_run_id,
        deployment_spec_id=prepared.deployment_spec_id,
        deployment_spec_digest=prepared.deployment_spec_sha256,
        generation=1,
        trading_mode="live",
    )
    spec = {
        "connector": "papertrade",
        "nautilus_config": {
            "venue": {
                "chain_id": owner.chain_id,
                "exchange": owner.exchange,
                "wallet_address": owner.wallet_address,
            }
        },
        "lifecycle_state": "running",
        "promotion_id": str(prepared.promotion_id),
    }
    return PlatformProcessContext(
        tenant_id=prepared.tenant_id,
        runner_id=prepared.target_runner_id,
        authority=authority,
        command_fingerprint="f" * 64,
        _spec_bytes=canonical_platform_bytes(spec),
    )


def test_platform_opening_checks_durable_commit_under_original_lock(
    commitment_material, monkeypatch
):
    registry, owner, prepared, registration = commitment_material
    request = registry.read_handoff(owner)
    context = platform_opening_context(owner, request, prepared)
    with registry.account_guard(owner) as guard:
        with pytest.raises(RuntimeAuthorityError, match="no committed platform handoff"):
            guard.verify_platform_handoff_opening(context)
        checkpoint = guard.prepare_handoff()
        result = guard.commit_handoff(checkpoint, prepared, flat_witness(), maximum_age=15)

    reopened = RuntimeAuthorityRegistry.open(registry.root, identity_probe=probe)
    monkeypatch.setattr("custos.core.local_runtime_state.time.time", lambda: 1000)
    with reopened.account_guard(owner) as guard:
        assert guard.verify_platform_handoff_opening(context) == result
        assert guard.verify_platform_handoff_opening(context) == result
        with pytest.raises(RuntimeAccountOccupied):
            with registry.account_guard(owner):
                pytest.fail("competing guard entered the held account")
    with pytest.raises(RuntimeFenceStale, match="closed"):
        guard.verify_platform_handoff_opening(context)
    assert reopened.read(owner) == registration
    assert reopened.read_handoff_commit(owner) == result


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("wallet_address", "0x" + "9" * 40),
        ("chain_id", True),
        ("exchange", "0x" + "9" * 40),
        ("connector", "sodex"),
        ("tenant_id", "other-platform"),
        ("runner_id", uuid4()),
        ("deployment_instance_id", uuid4()),
        ("deployment_spec_id", uuid4()),
        ("deployment_spec_digest", "5" * 64),
        ("promotion_id", str(uuid4())),
        ("generation", 2),
        ("trading_mode", "testnet"),
        ("lifecycle_state", "paused"),
    ),
    ids=lambda value: str(value) if isinstance(value, str) and value.isidentifier() else None,
)
def test_platform_opening_refuses_other_signed_targets(commitment_material, field, value):
    registry, owner, prepared, registration = commitment_material
    request = registry.read_handoff(owner)
    context = platform_opening_context(owner, request, prepared)
    spec = context.spec
    venue = spec["nautilus_config"]["venue"]
    if field in venue:
        venue[field] = value
        context = replace(context, _spec_bytes=canonical_platform_bytes(spec))
    elif field in spec:
        spec[field] = value
        context = replace(context, _spec_bytes=canonical_platform_bytes(spec))
    elif field in {"tenant_id", "runner_id"}:
        context = replace(context, **{field: value})
    else:
        context = replace(context, authority=replace(context.authority, **{field: value}))
    with registry.account_guard(owner) as guard:
        result = guard.commit_handoff(
            guard.prepare_handoff(), prepared, flat_witness(), maximum_age=15
        )
    with registry.account_guard(owner) as guard:
        with pytest.raises(RuntimeAuthorityError, match="platform opening"):
            guard.verify_platform_handoff_opening(context)
    assert registry.read_handoff_commit(owner) == result
    assert registry.read(owner) == registration


@pytest.mark.asyncio
@pytest.mark.parametrize("superseded", (False, True))
async def test_production_opening_rechecks_command_while_holding_the_account(
    commitment_material, monkeypatch, superseded
):
    from custos.core.engine_lifecycle import EngineLifecycleBlocked
    from custos.engines.nautilus import platform_account_identity

    registry, owner, prepared, _ = commitment_material
    request = registry.read_handoff(owner)
    context = platform_opening_context(owner, request, prepared)
    with registry.account_guard(owner) as guard:
        guard.commit_handoff(guard.prepare_handoff(), prepared, flat_witness(), maximum_age=15)
    checked_under_lock = False
    reads = 0

    def snapshot(authority):
        nonlocal checked_under_lock, reads
        assert authority == context.authority
        reads += 1
        if reads == 1:
            return SimpleNamespace(context=context)
        with pytest.raises(RuntimeAccountOccupied):
            with registry.account_guard(owner):
                pytest.fail("durable command recheck lost the account guard")
        checked_under_lock = True
        current = replace(context, command_fingerprint="5" * 64) if superseded else context
        return SimpleNamespace(context=current)

    monkeypatch.setattr(platform_account_identity, "load_production_service_identity", object)
    monkeypatch.setattr(platform_account_identity, "open_production_registry", lambda _: registry)
    verified = SimpleNamespace(
        command=SimpleNamespace(**asdict(context.authority)),
        command_fingerprint=context.command_fingerprint,
    )
    store = SimpleNamespace(platform_process_snapshot=snapshot)
    operation = platform_account_identity.verify_production_papertrade_opening(store, verified)
    if superseded:
        with pytest.raises(EngineLifecycleBlocked, match="host handoff could not be verified"):
            await operation
    else:
        await operation
    assert checked_under_lock
    assert registry.observe(owner).lock_state == "free"


@pytest.fixture
async def signed_handoff_target(commitment_material, tmp_path, request):
    from tests.integration.platform_process_fence_worker import signed_process_store

    registry, owner, prepared, _ = commitment_material
    handoff = registry.read_handoff(owner)
    venue = {
        "chain_id": owner.chain_id,
        "exchange": owner.exchange,
        "wallet_address": owner.wallet_address,
    }
    window = getattr(request, "param", {"risk_increase_until": 212, "exit_until": 8000})
    if window is not None:
        venue["execution_window"] = window
    store, verified = await signed_process_store(
        tmp_path / "signed-runner.sqlite3",
        {
            "connector": "papertrade",
            "trading_mode": "live",
            "pairs": ["BTC-USD-PERP"],
            "leverage": 5,
            "tenant_id": prepared.tenant_id,
            "runner_id": str(prepared.target_runner_id),
            "instance_id": str(handoff.target_run_id),
            "promotion_id": str(prepared.promotion_id),
            "generation": 1,
            "venue": venue,
        },
    )
    prepared = replace(
        prepared,
        deployment_spec_id=verified.command.deployment_spec_id,
        deployment_spec_sha256=verified.command.deployment_spec_digest,
    )
    with registry.account_guard(owner) as guard:
        committed = guard.commit_handoff(
            guard.prepare_handoff(), prepared, flat_witness(), maximum_age=15
        )
    reopened = RuntimeAuthorityRegistry.open(registry.root, identity_probe=probe)
    return reopened, owner, committed, store, verified


@pytest.mark.asyncio
async def test_signed_papertrade_command_matches_committed_host_after_registry_reopen(
    signed_handoff_target, monkeypatch
):
    from custos.engines.nautilus import platform_account_identity

    reopened, owner, committed, store, verified = signed_handoff_target
    desired = await store.load_durable_desired_command(verified.command.deployment_instance_id)
    assert (
        verified.command.is_papertrade_opening_start and desired.command.is_papertrade_opening_start
    )
    monkeypatch.setattr(platform_account_identity, "load_production_service_identity", object)
    monkeypatch.setattr(platform_account_identity, "open_production_registry", lambda _: reopened)
    await platform_account_identity.verify_production_papertrade_opening(store, verified)
    assert reopened.read_handoff_commit(owner) == committed
    assert reopened.observe(owner).lock_state == "free"


@pytest.mark.parametrize(
    "overrides",
    [
        {"event_type": "DeploymentSpecReadyForRunner"},
        {"event_type": "DeploymentInstanceDesiredStateChanged"},
        {"event_type": "PapertradeOpeningObservationStart", "lifecycle_state": "stopped"},
        {"generation": 2},
        {"actor_assertion_jti": str(uuid4())},
        {"connector": "sodex", "event_type": "PapertradeOpeningObservationStart"},
    ],
)
async def test_papertrade_observation_start_is_bound_to_the_signed_initial_command(
    tmp_path, overrides
):
    from custos.core.runner_command_intake import CommandVerificationError
    from tests.integration.platform_process_fence_worker import signed_process_store

    owner = account()
    options = {
        "connector": "papertrade",
        "trading_mode": "live",
        "venue": {
            "chain_id": owner.chain_id,
            "exchange": owner.exchange,
            "wallet_address": owner.wallet_address,
        },
        **overrides,
    }
    with pytest.raises(CommandVerificationError, match="opening observation start authority"):
        await signed_process_store(tmp_path / "rejected.sqlite3", options)
    assert not (tmp_path / "rejected.sqlite3").exists()


async def test_papertrade_cannot_refuse_an_opening_release_without_held_cash(signed_handoff_target):
    from hashlib import sha256
    from uuid import UUID

    from custos.core.opening_inventory_contract import unavailable_opening_inventory
    from custos.core.runner_fact import (
        RunnerStateAuthorityError,
        _canonical_json_bytes,
        runner_fact_capability_shape,
    )
    from tests.test_runner_fact_store import _runner_authority
    from tests.test_runner_opening_release_command import local_release, signed

    _, account, _, store, desired = signed_handoff_target
    projectors, contracts = runner_fact_capability_shape(opening_release=True)
    manifest = {"fact_kind_projectors": projectors, "runner_fact_contracts": contracts}
    digest = sha256(_canonical_json_bytes(manifest)).hexdigest()
    store._authority_resolver = lambda command: replace(
        _runner_authority(command), capability_manifest_digest=digest
    )
    authority = store._authority_resolver(desired)
    authenticator, subject, event = local_release(desired)
    event["payload"].update(
        account_identity={
            "kind": "papertrade_account",
            "account": {
                "chain_id": account.chain_id,
                "exchange": account.exchange,
                "wallet_address": account.wallet_address,
            },
        },
        currency="USDC",
    )
    await store.record_opening_release(
        authenticator, subject=subject, signed_envelope=signed(subject, event)
    )
    with pytest.raises(RunnerStateAuthorityError, match="lacks its held cash proof"):
        await store.commit_refused_opening_release(
            authenticator,
            release_id=UUID(event["payload"]["release_id"]),
            capability_manifest=manifest,
            amount="0",
            currency="USDC",
            observed_at=event["occurred_at"],
            inventory=unavailable_opening_inventory(authority, "papertrade"),
        )
    assert store.load_pending_opening_release(authority.deployment_instance_id, authenticator)
    assert not await store._outbox.pending()


@pytest.fixture
def papertrade_process_account(signed_handoff_target):
    from custos.core.platform_process_identity import PlatformAccountAliases, signed_account_aliases

    _, owner, _, store, verified = signed_handoff_target
    context = store.platform_process_snapshot(
        EngineLifecycleAuthority.from_verified_command(verified)
    ).context
    return PlatformAccountAliases._from_native_resolution(
        context,
        signed_account_aliases(context),
        canonical_platform_bytes(asdict(owner)),
    )


@pytest.fixture
def papertrade_platform_credential(signed_handoff_target):
    _, owner, _, _, verified = signed_handoff_target
    return {
        "api_key": owner.wallet_address,
        "api_secret": "0x" + "6" * 64,
        "scope_digest": verified.command.deployment_spec["credential_scope"]["scope_digest"],
        "permission_scope": "trade_no_withdraw",
    }


@pytest.fixture
def papertrade_platform_artifact(signed_handoff_target):
    OmsType = pytest.importorskip("nautilus_trader.model").OmsType

    _, _, _, _, verified = signed_handoff_target
    scope = verified.command.to_runtime_spec()
    strategy_config = SimpleNamespace(
        trading=SimpleNamespace(
            connector=scope.connector, pairs=scope.pairs, leverage=scope.leverage
        ),
        external_order_instrument_ids=[f"{pair}.PAPERTRADE" for pair in scope.pairs],
        oms_type=OmsType.HEDGING,
    )
    return SimpleNamespace(
        activation_id="papertrade-test-activation",
        create_strategy=lambda: SimpleNamespace(config=strategy_config),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["claims", "pairs", "leverage", "fractional_leverage", "oms", "raw_oms", "activation"]
)
async def test_host_rejects_mismatched_papertrade_strategy_before_creating_journal(
    signed_handoff_target,
    papertrade_platform_credential,
    papertrade_platform_artifact,
    tmp_path,
    monkeypatch,
    case,
):
    from nautilus_trader.model import OmsType

    from custos.core.engine_protocol import EngineDeploymentRefused
    from custos.core.platform_process_fence import PlatformProcessRegistry
    from custos.engines.nautilus import papertrade_platform_opening as opening
    from custos.engines.nautilus.host import NtTradingNodeHost
    from custos.engines.nautilus.platform_account_identity import PlatformExecutionProcessFence

    handoff, owner, _, store, verified = signed_handoff_target
    authority = EngineLifecycleAuthority.from_verified_command(verified)
    platform = PlatformProcessRegistry.initialize(tmp_path / "platform", host_scope_id=uuid4())
    platform.register_store(store)
    fence = PlatformExecutionProcessFence(platform, store)
    built = []
    strategy = papertrade_platform_artifact.create_strategy()
    reason = "strategy_trading_scope_mismatch"
    if case == "claims":
        strategy.config.external_order_instrument_ids = ["ETH-USD-PERP.PAPERTRADE"]
    elif case == "pairs":
        strategy.config.trading.pairs = ["ETH-USD-PERP"]
    elif case == "leverage":
        strategy.config.trading.leverage = 2
    elif case == "fractional_leverage":
        strategy.config.trading.leverage = 5.5
    elif case in {"oms", "raw_oms"}:
        strategy.config.oms_type = OmsType.NETTING if case == "oms" else int(OmsType.HEDGING)
        reason = "papertrade_strategy_position_routing_invalid"
    else:
        papertrade_platform_artifact.activation_id = ""
        reason = "strategy_activation_missing"

    def create_strategy():
        assert handoff.observe(owner).lock_state == "held"
        return strategy

    papertrade_platform_artifact.create_strategy = create_strategy

    async def open_preparation(actual_authority):
        assert actual_authority == authority
        return opening.PapertradeClosedOpening(platform, store, handoff, authority)

    def build(*_args):
        built.append(True)
        raise AssertionError("mismatched strategy reached Native construction")

    monkeypatch.setattr(fence, "open_papertrade_preparation", open_preparation)
    monkeypatch.setattr(opening, "_build_native_node", build)
    command = verified.command.to_runtime_spec().model_dump(mode="python")
    if case in {"pairs", "claims"}:
        command["pairs"] = ["ETH-USD-PERP"]
    elif case == "leverage":
        command["leverage"] = 2
    try:
        host = NtTradingNodeHost(platform_process_fence=fence)
        with pytest.raises(EngineDeploymentRefused) as refusal:
            await host.deploy(
                command,
                papertrade_platform_credential,
                papertrade_platform_artifact,
            )
        assert refusal.value.reason_code == reason
        assert not tuple((tmp_path / "platform").glob("papertrade-*.redb"))
        assert built == []
        assert store.platform_process_snapshot(authority).current_owner_id is None
        assert handoff.observe(owner).lock_state == "free"
    finally:
        platform.close()


@pytest.mark.parametrize("selected", ["independent", "platform", "platform_missing_hold"])
def test_papertrade_opening_injects_the_build_selected_native_hold(monkeypatch, tmp_path, selected):
    import sys

    from custos_toolkit.contracts import engine_profile

    from custos.core.engine_protocol import EngineDeploymentRefused
    from custos.core.platform_process_fence import PlatformPapertradeJournal
    from custos.engines.nautilus import papertrade_platform_opening as opening

    pytest.importorskip("nautilus_trader.model")
    seen = []

    class Blocker:
        def require_account_observation(self):
            seen.append("require_account")

        def set_observation_valid_until_ns(self, expiry):
            assert expiry == 0
            seen.append("initially_closed")

    class Hold:
        def release(self):
            pytest.fail("opening observation released the Native hold")

    adapter = SimpleNamespace(
        PapertradeExecutionClientConfig=lambda *args, **kwargs: kwargs,
        PapertradeRiskBlocker=Blocker,
    )
    if selected == "platform":
        adapter.PapertradeExecutionHold = Hold
    monkeypatch.setitem(sys.modules, "nautilus_trader.adapters.papertrade", adapter)
    monkeypatch.setattr(
        engine_profile,
        "ENGINE_PROFILE_ID",
        (
            "native-capture-darwin7-v1"
            if selected == "independent"
            else "native-papertrade-darwin8-v1"
        ),
    )
    monkeypatch.setattr(opening, "_build_papertrade_account_node", lambda config, name: config)
    journal = PlatformPapertradeJournal(
        tmp_path / "papertrade.redb", "0x" + "0" * 40, None, None, 0
    )
    args = (account(), journal, "fixture", 5, opening._ExecutionWindow(5000, 7000))
    if selected == "platform_missing_hold":
        with pytest.raises(EngineDeploymentRefused) as error:
            opening._build_native_node(*args)
        assert error.value.reason_code == "papertrade_native_execution_hold_unavailable"
        return
    first, second = opening._build_native_node(*args), opening._build_native_node(*args)
    assert seen == ["require_account", "initially_closed"] * 2
    if selected == "independent":
        assert "execution_hold" not in first and "execution_hold" not in second
    else:
        assert type(first["execution_hold"]) is type(second["execution_hold"]) is Hold
        assert first["execution_hold"] is not second["execution_hold"]


@pytest.mark.asyncio
async def test_platform_process_owns_the_original_lock_until_it_closes(
    signed_handoff_target, papertrade_process_account, tmp_path
):
    from custos.core.platform_process_fence import PlatformProcessRegistry
    from custos.core.platform_process_identity import PlatformFenceError

    handoff, owner, receipt, store, _ = signed_handoff_target
    registry = PlatformProcessRegistry.initialize(tmp_path / "platform", host_scope_id=uuid4())
    registry.register_store(store)
    with pytest.raises(PlatformFenceError, match="platform_handoff_account_unavailable"):
        registry.claim_closed(store, papertrade_process_account)
    with registry.claim_closed(
        store, papertrade_process_account, handoff_registry=handoff
    ) as lease:
        lease.assert_current()
        assert store.load_opening_gate_state_sync(lease.authority, lease) == "awaiting_release"
        assert handoff.observe(owner).lock_state == "held"
        coordinates = {
            "chain_id": owner.chain_id,
            "exchange": owner.exchange,
            "wallet_address": owner.wallet_address,
        }
        inventory = {
            "scope": {
                "connector": "papertrade",
                "source": {
                    "kind": "papertrade_venue_account",
                    "account": coordinates,
                },
            }
        }
        lease.require_observed_account(inventory)
        coordinates["wallet_address"] = "0x" + "9" * 40
        with pytest.raises(PlatformFenceError, match="platform_adapter_identity_differs"):
            lease.require_observed_account(inventory)
        with pytest.raises(RuntimeAccountOccupied):
            with handoff.account_guard(owner):
                pytest.fail("platform process has not released the account")
        with pytest.raises(PlatformFenceError, match="platform_account_occupied"):
            registry.claim_closed(store, papertrade_process_account, handoff_registry=handoff)
    assert handoff.observe(owner).lock_state == "free"
    assert handoff.read_handoff_commit(owner) == receipt
    registry.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("same_wallet", "dispose_blocked"), [(True, False), (False, False), (False, True)]
)
async def test_papertrade_native_probe_precedes_platform_binding(
    signed_handoff_target,
    papertrade_platform_credential,
    papertrade_platform_artifact,
    tmp_path,
    monkeypatch,
    same_wallet,
    dispose_blocked,
):
    import json

    from custos.core.platform_process_fence import PlatformProcessRegistry
    from custos.core.platform_process_identity import PlatformFenceError
    from custos.engines.nautilus import papertrade_platform_opening as opening

    handoff, owner, _, store, verified = signed_handoff_target
    authority = EngineLifecycleAuthority.from_verified_command(verified)
    registry = PlatformProcessRegistry.initialize(tmp_path / "platform", host_scope_id=uuid4())
    registry.register_store(store)
    events = []
    native_wallet = owner.wallet_address if same_wallet else "0x" + "9" * 40

    def build(account, journal, secret, leverage, window):
        assert account == owner
        assert handoff.observe(owner).lock_state == "held"
        assert secret == papertrade_platform_credential["api_secret"]
        assert leverage == verified.command.to_runtime_spec().leverage
        assert (window.risk_increase_until, window.exit_until) == (212, 8000)
        assert journal.native_open_args == {"journal_mode": "initialize_new"}
        journal.path.touch(mode=0o600)
        events.append("build")

        def probe():
            events.append("probe")
            snapshot = {
                "schema_version": 1,
                "journal_id": str(uuid4()),
                "revision": 1,
                "owner": (f"{owner.chain_id}:{owner.exchange}:{native_wallet}:PAPERTRADE-001"),
                "canonical_path": str(journal.path),
            }
            return SimpleNamespace(snapshot_json=lambda: json.dumps(snapshot))

        def dispose():
            assert handoff.observe(owner).lock_state == "held"
            if dispose_blocked:
                raise RuntimeError("injected disposal failure")
            events.append("dispose")

        return SimpleNamespace(dispose=dispose, test_probe=probe)

    monkeypatch.setattr(opening, "_build_native_node", build)
    monkeypatch.setattr(opening, "_native_journal_probe", lambda node: node.test_probe())
    prepared = opening.PapertradeClosedOpening(registry, store, handoff, authority)
    try:
        if same_wallet:
            prepared.prepare(papertrade_platform_credential, artifact=papertrade_platform_artifact)
            assert store.load_opening_gate_state_sync(authority) == "awaiting_release"
            assert store.platform_process_snapshot(authority).current_owner_id is not None
            assert handoff.observe(owner).lock_state == "held"
            assert events == ["build", "probe"]
        elif not dispose_blocked:
            with pytest.raises(PlatformFenceError, match="platform_adapter_identity_differs"):
                prepared.prepare(
                    papertrade_platform_credential, artifact=papertrade_platform_artifact
                )
            assert store.platform_process_snapshot(authority).current_owner_id is None
            assert handoff.observe(owner).lock_state == "free"
        else:
            with pytest.raises(RuntimeError, match="injected disposal failure"):
                prepared.prepare(
                    papertrade_platform_credential, artifact=papertrade_platform_artifact
                )
            assert store.platform_process_snapshot(authority).current_owner_id is None
            assert handoff.observe(owner).lock_state == "held"
    finally:
        dispose_blocked = False
        prepared.close()
        registry.close()
    assert events == ["build", "probe", "dispose"]
    assert handoff.observe(owner).lock_state == "free"


@pytest.mark.asyncio
@pytest.mark.parametrize("same_wallet", [True, False])
async def test_fixed_papertrade_node_is_checked_by_the_host_before_start(
    signed_handoff_target,
    papertrade_platform_credential,
    papertrade_platform_artifact,
    tmp_path,
    monkeypatch,
    same_wallet,
):
    pytest.importorskip("nautilus_trader.adapters.papertrade")
    import nautilus_trader

    from custos.core.engine_protocol import EngineDependencyUnavailable, EngineDeploymentRefused
    from custos.core.platform_process_fence import PlatformProcessRegistry
    from custos.engines.nautilus import papertrade_platform_opening as opening
    from custos.engines.nautilus.host import NtTradingNodeHost
    from custos.engines.nautilus.platform_account_identity import PlatformExecutionProcessFence

    if nautilus_trader.__version__ != "2.0.0rc5+papertrade.7":
        pytest.skip("fixed Papertrade Native candidate is required")
    handoff, owner, _, store, verified = signed_handoff_target
    authority = EngineLifecycleAuthority.from_verified_command(verified)
    platform = PlatformProcessRegistry.initialize(tmp_path / "platform", host_scope_id=uuid4())
    platform.register_store(store)
    fence = PlatformExecutionProcessFence(platform, store)

    async def open_preparation(actual_authority):
        assert actual_authority == authority
        return opening.PapertradeClosedOpening(platform, store, handoff, authority)

    real_build = opening._build_native_node

    async def observation(_opening):
        return SimpleNamespace(flat=flat_witness())

    def build(account, journal, secret, leverage, window):
        if not same_wallet:
            account = replace(account, wallet_address="0x" + "9" * 40)
        return real_build(account, journal, secret, leverage, window)

    monkeypatch.setattr(fence, "open_papertrade_preparation", open_preparation)
    monkeypatch.setattr(opening, "_build_native_node", build)
    monkeypatch.setattr(opening.PapertradeClosedOpening, "observe", observation)
    host = NtTradingNodeHost(platform_process_fence=fence)
    command = verified.command.to_runtime_spec().model_dump(mode="python")
    if same_wallet:
        with pytest.raises(EngineDependencyUnavailable, match="signed opening observation"):
            await host.deploy(command, papertrade_platform_credential, papertrade_platform_artifact)
    else:
        with pytest.raises(EngineDeploymentRefused) as refusal:
            await host.deploy(command, papertrade_platform_credential, papertrade_platform_artifact)
        assert refusal.value.reason_code == "platform_adapter_identity_differs"
    snapshot = store.platform_process_snapshot(authority)
    assert (snapshot.current_owner_id is not None) == same_wallet
    assert host.node_holder() is None
    assert store.load_opening_gate_state_sync(authority) == "awaiting_release"
    assert handoff.observe(owner).lock_state == "free"
    platform.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "signed_handoff_target",
    [
        None,
        {"risk_increase_until": True, "exit_until": 8000},
        {"risk_increase_until": 210, "exit_until": 8000},
        {"risk_increase_until": 300, "exit_until": 3841},
        {"risk_increase_until": 5000, "exit_until": 4999},
    ],
    indirect=True,
)
async def test_signed_platform_window_fails_before_native_build(
    signed_handoff_target,
    papertrade_platform_credential,
    papertrade_platform_artifact,
    tmp_path,
    monkeypatch,
):
    from custos.core.engine_protocol import EngineDeploymentRefused
    from custos.core.platform_process_fence import PlatformProcessRegistry
    from custos.engines.nautilus import papertrade_platform_opening as opening

    handoff, owner, _, store, verified = signed_handoff_target
    authority = EngineLifecycleAuthority.from_verified_command(verified)
    registry = PlatformProcessRegistry.initialize(tmp_path / "platform", host_scope_id=uuid4())
    registry.register_store(store)
    prepared = opening.PapertradeClosedOpening(registry, store, handoff, authority)

    def refuse_build(*_args):
        pytest.fail("invalid signed execution window reached Native")

    monkeypatch.setattr(opening, "_build_native_node", refuse_build)
    try:
        with pytest.raises(EngineDeploymentRefused, match="execution window") as refusal:
            prepared.prepare(papertrade_platform_credential, artifact=papertrade_platform_artifact)
        assert refusal.value.reason_code == "papertrade_execution_window_invalid"
        assert handoff.observe(owner).lock_state == "free"
        assert store.platform_process_snapshot(authority).current_owner_id is None
    finally:
        prepared.close()
        registry.close()


@pytest.mark.asyncio
async def test_platform_native_never_starts_if_session_does_not_cover_exit(
    signed_handoff_target,
    papertrade_platform_credential,
    papertrade_platform_artifact,
    tmp_path,
    monkeypatch,
):
    import json

    from custos.core.platform_process_fence import PlatformProcessRegistry
    from custos.engines.nautilus import papertrade_platform_opening as opening
    from custos.engines.nautilus.production_handoff_chain import FinalizedSessionObservation

    handoff, owner, _, store, verified = signed_handoff_target
    authority = EngineLifecycleAuthority.from_verified_command(verified)
    registry = PlatformProcessRegistry.initialize(tmp_path / "platform", host_scope_id=uuid4())
    registry.register_store(store)
    prepared = opening.PapertradeClosedOpening(registry, store, handoff, authority)

    async def chain(*_args, **_kwargs):
        assert handoff.observe(owner).lock_state == "held"
        return FinalizedSessionObservation(110, "0x" + "a" * 64, 210, True, 8000)

    def build(account, journal, *_args):
        journal.path.touch(mode=0o600)
        snapshot = {
            "schema_version": 1,
            "journal_id": str(uuid4()),
            "revision": 1,
            "owner": f"{account.chain_id}:{account.exchange}:{account.wallet_address}:PAPERTRADE-001",
            "canonical_path": str(journal.path),
        }
        return SimpleNamespace(
            dispose=lambda: None,
            probe=SimpleNamespace(snapshot_json=lambda: json.dumps(snapshot)),
            handle=lambda: pytest.fail(
                "session ending at the exit deadline reached Native startup"
            ),
        )

    monkeypatch.setattr(opening, "_require_direct_connection", lambda: None)
    monkeypatch.setattr(opening, "_observe_chain", chain)
    monkeypatch.setattr(opening, "_build_native_node", build)
    monkeypatch.setattr(opening, "_native_journal_probe", lambda node: node.probe)
    try:
        prepared.prepare(papertrade_platform_credential, artifact=papertrade_platform_artifact)
        with pytest.raises(RuntimeAuthorityError, match="cover the signed exit deadline"):
            await prepared.observe()
        assert handoff.observe(owner).lock_state == "held"
        assert store.load_opening_gate_state_sync(authority) == "awaiting_release"
    finally:
        prepared.close()
        registry.close()
    assert handoff.observe(owner).lock_state == "free"


@pytest.mark.parametrize("candidate", ["legacy", "usable", "missing"])
def test_platform_send_confirmation_is_required_for_the_selected_native_version(
    monkeypatch, candidate
):
    import sys

    from custos_toolkit.contracts import engine_profile

    from custos.core.engine_protocol import EngineDeploymentRefused
    from custos.engines.nautilus import papertrade_platform_opening as opening

    def callback(_document):
        return False

    cfg = {}
    holder = SimpleNamespace(_native_send_gate=None, _acknowledge_native_send=callback)
    monkeypatch.setattr(
        engine_profile,
        "ENGINE_VERSION",
        "2.0.0rc5+papertrade.9" if candidate == "legacy" else "2.0.0rc5+papertrade.10",
    )
    adapter = SimpleNamespace()
    if candidate == "usable":
        adapter.PapertradeDispatchGate = lambda acknowledge: SimpleNamespace(
            acknowledge=acknowledge
        )
    monkeypatch.setitem(sys.modules, "nautilus_trader.adapters.papertrade", adapter)
    if candidate == "missing":
        with pytest.raises(EngineDeploymentRefused) as refused:
            opening.PapertradeClosedOpening._add_native_send_gate(holder, cfg)
        assert refused.value.reason_code == "papertrade_native_send_confirmation_unavailable"
        assert not cfg
    else:
        opening.PapertradeClosedOpening._add_native_send_gate(holder, cfg)
        if candidate == "usable":
            assert cfg["dispatch_gate"] is holder._native_send_gate
            assert holder._native_send_gate.acknowledge is callback
        else:
            assert not cfg


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", ["legacy", "unacknowledged", "acknowledged"])
async def test_papertrade_predecessor_release_requires_the_original_unacknowledged_send_arm(
    signed_handoff_target,
    papertrade_platform_credential,
    papertrade_platform_artifact,
    tmp_path,
    monkeypatch,
    prior,
):
    import json
    from datetime import UTC, datetime, timedelta
    from decimal import Decimal

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from custos.core.local_runtime_state import RuntimeStoreIdentity
    from custos.core.order_nonexecution import NativeDispatchAcknowledgement, NativeDispatchBinding
    from custos.core.platform_process_fence import PlatformProcessRegistry
    from custos.core.runner_fact import RunnerStateAuthorityError
    from custos.core.utc_time import render_utc
    from custos.engines.nautilus import papertrade_platform_opening as opening
    from tests.test_runner_policy_runtime import _verified_policy

    handoff, owner, _, store, verified = signed_handoff_target
    authority = EngineLifecycleAuthority.from_verified_command(verified)
    registry = PlatformProcessRegistry.initialize(tmp_path / "platform-send", host_scope_id=uuid4())
    registry.register_store(store)
    journal_id = uuid4()
    revision = 10
    now = datetime.now(UTC).replace(microsecond=0)
    policy = _verified_policy(
        Ed25519PrivateKey.generate(),
        tenant_id=verified.command.tenant_id,
        runner_id=verified.command.runner_id,
        trading_mode="live",
        settlement_currency="USDC",
        max_order="500",
        max_total="2000",
        effective_at=render_utc(now - timedelta(minutes=1)),
        expires_at=render_utc(now + timedelta(hours=1)),
    )
    await store.record_verified_runner_safety_policy(policy)
    identifier = "old-opening"
    instance = authority.deployment_instance_id
    with store._outbox._connect() as connection:
        connection.execute(
            "INSERT INTO order_reservation VALUES(?,?,?,'500','0','0','reserved',1)",
            (str(instance), identifier, str(policy.policy.policy_id)),
        )

    def build(account, journal, *_args):
        assert handoff.observe(owner).lock_state == "held"
        if journal.journal_id is None:
            journal.path.touch(mode=0o600)
        return SimpleNamespace(
            dispose=lambda: None,
            probe=SimpleNamespace(
                snapshot_json=lambda: json.dumps(
                    {
                        "schema_version": 1,
                        "journal_id": str(journal_id),
                        "revision": revision,
                        "owner": f"{account.chain_id}:{account.exchange}:{account.wallet_address}:PAPERTRADE-001",
                        "canonical_path": str(journal.path),
                    }
                )
            ),
        )

    monkeypatch.setattr(opening, "_build_native_node", build)
    monkeypatch.setattr(opening, "_native_journal_probe", lambda node: node.probe)
    binding = NativeDispatchBinding(
        client_order_id=identifier,
        native_account_id="PAPERTRADE-001",
        client_id="PAPERTRADE",
        instrument_id="BTC-USD-PERP.PAPERTRADE",
        side="BUY",
        quantity=Decimal("500"),
        quote_quantity=True,
        reduce_only=False,
        target=None,
        submission_params_keccak256="0x" + "11" * 32,
    )
    receipt = NativeDispatchAcknowledgement(
        binding,
        journal_id,
        11,
        "0x" + "22" * 32,
        "0x" + "33" * 32,
        1000,
    )
    first = opening.PapertradeClosedOpening(registry, store, handoff, authority)
    second = opening.PapertradeClosedOpening(registry, store, handoff, authority)
    try:
        _, _, lease, _ = first.prepare(
            papertrade_platform_credential, artifact=papertrade_platform_artifact
        )
        with (
            store._platform_control_writer(authority) as connection,
            lease.dispatch_control(connection),
        ):
            store.record_papertrade_opening_queued_sync(lease, identifier)
        native = None if prior == "legacy" else (binding, RuntimeStoreIdentity(journal_id, 10))
        with (
            store._platform_control_writer(authority) as connection,
            lease.dispatch_control(connection),
        ):
            assert store.record_papertrade_opening_attempt_sync(lease, identifier, native=native)
        if prior == "acknowledged":
            revision = 11
            with (
                store._platform_control_writer(authority) as connection,
                lease.dispatch_control(connection),
            ):
                store.acknowledge_papertrade_native_send_sync(lease, receipt)
                store.acknowledge_papertrade_native_send_sync(
                    lease, replace(receipt, journal_revision=12)
                )
            with (
                pytest.raises(RunnerStateAuthorityError, match="conflicts with its first receipt"),
                store._platform_control_writer(authority) as connection,
                lease.dispatch_control(connection),
            ):
                store.acknowledge_papertrade_native_send_sync(
                    lease, replace(receipt, intent_id="0x" + "99" * 32)
                )
            lease.checkpoint()
        first.close()
        revision = 12
        _, _, successor, _ = second.prepare(
            papertrade_platform_credential, artifact=papertrade_platform_artifact
        )
        assert successor.process_epoch > lease.process_epoch
        with (
            pytest.raises(RunnerStateAuthorityError, match="armed order"),
            store._platform_control_writer(authority) as connection,
            successor.dispatch_control(connection),
        ):
            store.acknowledge_papertrade_native_send_sync(
                successor, replace(receipt, journal_revision=12)
            )
        with (
            store._platform_control_writer(authority) as connection,
            successor.dispatch_control(connection),
        ):
            released = store.release_unsent_papertrade_opening_sync(
                successor, identifier, RuntimeStoreIdentity(journal_id, revision)
            )
        assert released is (prior == "unacknowledged")
        assert store.load_order_reservation_sync(instance, identifier).reserved_notional == (
            0 if released else Decimal("500")
        )
    finally:
        first.close()
        second.close()
        registry.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", [None, "failed_task", "retirement_rollback"])
async def test_platform_flat_stop_witness_is_atomic_with_the_original_process_retirement(
    signed_handoff_target,
    papertrade_platform_credential,
    papertrade_platform_artifact,
    monkeypatch,
    tmp_path,
    interruption,
):
    import hashlib
    import json
    from contextlib import contextmanager
    from datetime import UTC, datetime

    from custos.core.engine_protocol import EngineStopBoundary
    from custos.core.platform_process_fence import PlatformProcessRegistry
    from custos.core.platform_process_identity import PlatformFenceError
    from custos.core.runtime_handoff import SourceSessionWitness, SourceStopWitness
    from custos.engines.nautilus import papertrade_platform_opening as opening
    from tests.integration.platform_process_fence_worker import signed_process_store

    handoff, owner, _, store, source = signed_handoff_target
    authority = EngineLifecycleAuthority.from_verified_command(source)
    registry = PlatformProcessRegistry.initialize(
        tmp_path / "platform-flat-stop", host_scope_id=uuid4()
    )
    registry.register_store(store)
    prepared = opening.PapertradeClosedOpening(registry, store, handoff, authority)
    journal_id = uuid4()
    disposed = []

    def build(account, journal, *_args):
        journal.path.touch(mode=0o600)

        def dispose():
            assert handoff.observe(owner).lock_state == "held"
            disposed.append(True)

        return SimpleNamespace(
            dispose=dispose,
            journal_probe=SimpleNamespace(
                snapshot_json=lambda: json.dumps(
                    {
                        "schema_version": 1,
                        "journal_id": str(journal_id),
                        "revision": 10,
                        "owner": f"{account.chain_id}:{account.exchange}:{account.wallet_address}:PAPERTRADE-001",
                        "canonical_path": str(journal.path),
                    }
                )
            ),
        )

    monkeypatch.setattr(opening, "_build_native_node", build)
    monkeypatch.setattr(opening, "_native_journal_probe", lambda node: node.journal_probe)
    _, _, lease, _ = prepared.prepare(
        papertrade_platform_credential, artifact=papertrade_platform_artifact
    )
    claim_id = lease.owner_id
    original_context = lease._account.context
    assert registry.read_papertrade_stop_witness(claim_id) is None
    spec = source.command.deployment_spec
    _, stop = await signed_process_store(
        tmp_path / "stop-signer-fixture.sqlite3",
        {
            "connector": "papertrade",
            "trading_mode": "live",
            "tenant_id": source.command.tenant_id,
            "runner_id": str(source.command.runner_id),
            "instance_id": str(authority.deployment_instance_id),
            "generation": 2,
            "promotion_id": spec["promotion_id"],
            "scope_id": spec["credential_scope"]["scope_id"],
            "pairs": ["BTC-USD-PERP"],
            "leverage": 5,
            "venue": spec["execution_config"]["nautilus_config"]["venue"],
            "lifecycle_state": "stopped",
            "event_type": "DeploymentInstanceDesiredStateChanged",
        },
    )
    await store.record_desired_command(
        command=stop.command,
        command_fingerprint=stop.command_fingerprint,
        verification_receipt=stop.verification_receipt,
    )
    flat = SourceStopWitness(
        SourceSessionWitness(
            session_address=lease.registered_papertrade_journal.session_address,
            journal_id=journal_id,
            checkpoint_revision=8,
            account_snapshot_keccak256="0x" + "a" * 64,
            source_block=120,
            source_timestamp=200,
        ),
        trading_covered_block=122,
    )
    prepared._witnessed_stop = (stop, flat)
    prepared._stop_requested = True
    prepared._running = asyncio.get_running_loop().create_future()
    if interruption == "failed_task":
        prepared._running.set_exception(RuntimeError("fixture engine failure"))
        prepared._running.exception()
    else:
        prepared._running.set_result(None)
    if interruption == "retirement_rollback":
        transaction = registry._transaction

        @contextmanager
        def failed_commit(*, write=True):
            with transaction(write=write) as connection:
                yield connection
                if (
                    write
                    and connection.execute(
                        "SELECT 1 FROM platform_papertrade_stop_witnesses WHERE owner_id=?",
                        (str(claim_id),),
                    ).fetchone()
                ):
                    raise RuntimeError("fixture retirement commit interrupted")

        with monkeypatch.context() as fault:
            fault.setattr(registry, "_transaction", failed_commit)
            with pytest.raises(RuntimeError, match="retirement commit interrupted"):
                prepared.close()
        assert registry.read_papertrade_stop_witness(claim_id) is None
        assert handoff.observe(owner).lock_state == "held"
    prepared.close()
    try:
        assert handoff.observe(owner).lock_state == "free"
        assert disposed == [True]
        witness = registry.read_papertrade_stop_witness(claim_id)
        with handoff.account_guard(owner, require_registered=True) as guard:
            with pytest.raises(PlatformFenceError, match="platform_desired_stale"):
                guard.verify_platform_return_source(registry, store, original_context, stop)
        now = datetime.now(UTC)
        boundary = EngineStopBoundary(
            stop_requested_at=now,
            node_was_running=True,
            stopped_gracefully=interruption != "failed_task",
            run_task_failed=interruption == "failed_task",
            reaped=True,
            stop_effective_at=now,
        )
        await store.commit_stop_applied_and_enqueue_terminal(
            delivery_id="platform-return-stop",
            verified=stop,
            boundary=boundary,
            causes=boundary.stop_causes(),
        )
        if interruption == "failed_task":
            assert witness is None
            with handoff.account_guard(owner, require_registered=True) as guard:
                with pytest.raises(PlatformFenceError, match="platform_stop_evidence_unavailable"):
                    guard.verify_platform_return_source(registry, store, original_context, stop)
        else:
            prior = handoff.read_handoff_commit(owner)
            assert witness.flat == flat and witness.owner_id == claim_id
            assert witness.stop_fingerprint == stop.command_fingerprint
            assert witness.stop_generation == 2
            assert (
                witness.handoff_commit_sha256
                == hashlib.sha256(prior.canonical_payload().encode()).hexdigest()
            )
            with handoff.account_guard(owner, require_registered=True) as guard:
                assert (
                    guard.verify_platform_return_source(registry, store, original_context, stop)
                    == witness
                )
            alias = lease._account.aliases[-1]
            path = registry.binding.authority_root / "locks" / f"{alias.digest}.lock"
            backup = path.rename(path.with_suffix(".retained"))
            path.touch(mode=0o600)
            try:
                with handoff.account_guard(owner, require_registered=True) as guard:
                    with pytest.raises(PlatformFenceError, match="platform_alias_lock_replaced"):
                        guard.verify_platform_return_source(registry, store, original_context, stop)
            finally:
                backup.replace(path)
            with store._outbox._connect() as connection:
                connection.execute("UPDATE applied_deployments SET observed_status='quarantined'")
            with handoff.account_guard(owner, require_registered=True) as guard:
                with pytest.raises(PlatformFenceError, match="platform_desired_stale"):
                    guard.verify_platform_return_source(registry, store, original_context, stop)
    finally:
        registry.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["recover", "missing", "replacement", "uuid", "rollback", "session"]
)
async def test_signed_papertrade_reopens_only_the_registered_journal(
    signed_handoff_target,
    papertrade_platform_credential,
    papertrade_platform_artifact,
    tmp_path,
    monkeypatch,
    case,
):
    import json

    from custos.core.local_runtime_state import RuntimeStoreIdentity
    from custos.core.platform_process_fence import PlatformProcessRegistry
    from custos.core.platform_process_identity import PlatformFenceError
    from custos.engines.nautilus import papertrade_platform_opening as opening
    from tests.integration.platform_process_fence_worker import signed_process_store

    handoff, owner, _, store, verified = signed_handoff_target
    authority = EngineLifecycleAuthority.from_verified_command(verified)
    registry = PlatformProcessRegistry.initialize(tmp_path / "platform", host_scope_id=uuid4())
    registry.register_store(store)
    binding = registry.binding
    journal_id = uuid4()
    revision = 1
    calls = []

    def build(account, journal, *_args):
        assert handoff.observe(owner).lock_state == "held"
        calls.append(journal)
        if journal.journal_id is None:
            assert journal.native_open_args == {"journal_mode": "initialize_new"}
            journal.path.touch(mode=0o600)
        else:
            assert journal.native_open_args == {
                "journal_mode": "recover_existing",
                "expected_journal_id": str(journal_id),
                "minimum_journal_revision": 6,
            }

        def snapshot_json():
            observed_id = uuid4() if len(calls) == 2 and case == "uuid" else journal_id
            return json.dumps(
                {
                    "schema_version": 1,
                    "journal_id": str(observed_id),
                    "revision": revision,
                    "owner": f"{account.chain_id}:{account.exchange}:{account.wallet_address}:PAPERTRADE-001",
                    "canonical_path": str(journal.path),
                }
            )

        return SimpleNamespace(
            dispose=lambda: None,
            probe=SimpleNamespace(snapshot_json=snapshot_json),
        )

    monkeypatch.setattr(opening, "_build_native_node", build)
    monkeypatch.setattr(opening, "_native_journal_probe", lambda node: node.probe)
    first = opening.PapertradeClosedOpening(registry, store, handoff, authority)
    try:
        first.prepare(papertrade_platform_credential, artifact=papertrade_platform_artifact)
        assert store.load_opening_gate_state_sync(authority) == "awaiting_release"
        first._lease.bind_papertrade_native_strategy("Fixture-010")
        revision = 6
    finally:
        first.close()
        registry.close()
    assert handoff.observe(owner).lock_state == "free"

    path = calls[0].path
    credential = papertrade_platform_credential.copy()
    if case == "missing":
        path.unlink()
    elif case == "replacement":
        path.rename(path.with_suffix(".retained"))
        path.touch(mode=0o600)
    elif case == "session":
        credential["api_secret"] = "0x" + "7" * 64
    elif case == "rollback":
        revision = 5

    reopened = PlatformProcessRegistry.open_registered(binding)
    second = opening.PapertradeClosedOpening(reopened, store, handoff, authority)
    try:
        if case == "recover":
            second.prepare(credential, artifact=papertrade_platform_artifact)
            assert handoff.observe(owner).lock_state == "held"
            assert len(calls) == 2
            assert calls[1].path == path
            assert store.load_opening_gate_state_sync(authority) == "awaiting_release"
            assert second._lease.papertrade_native_strategy_id == "Fixture-010"
            second._lease.bind_papertrade_native_strategy("Fixture-010")
            with pytest.raises(PlatformFenceError, match="platform_storage_binding_differs"):
                second._lease.bind_papertrade_native_strategy("Changed-010")
            with pytest.raises(PlatformFenceError, match="platform_storage_identity_invalid"):
                second._lease.bind_papertrade_native_strategy("MissingTag")
            _assert_forked_lease_refuses(second._lease, RuntimeStoreIdentity(journal_id, revision))
            context = store.platform_process_snapshot(authority).context
            await signed_process_store(
                tmp_path / "signed-runner.sqlite3",
                {
                    "connector": "papertrade",
                    "trading_mode": "live",
                    "tenant_id": context.tenant_id,
                    "runner_id": str(context.runner_id),
                    "instance_id": str(authority.deployment_instance_id),
                    "promotion_id": context.spec["promotion_id"],
                    "venue": context.spec["nautilus_config"]["venue"],
                    "generation": 2,
                    "lifecycle_state": "stopped",
                },
            )
            revision = 7
        else:
            expected = {
                "missing": "platform_registry_storage_unavailable",
                "replacement": "platform_storage_replaced",
                "uuid": "platform_storage_replaced",
                "rollback": "platform_storage_continuity_regressed",
                "session": "platform_storage_binding_differs",
            }[case]
            with pytest.raises(PlatformFenceError, match=expected):
                second.prepare(credential, artifact=papertrade_platform_artifact)
            assert len(calls) == (2 if case in {"uuid", "rollback"} else 1)
    finally:
        second.close()
        reopened.close()
    assert handoff.observe(owner).lock_state == "free"
    if case == "recover":
        with sqlite3.connect(binding.authority_root / "registry.sqlite3") as connection:
            assert connection.execute(
                "SELECT revision FROM platform_papertrade_journals"
            ).fetchone() == (7,)
            with pytest.raises(sqlite3.IntegrityError, match="history is immutable"):
                connection.execute(
                    "UPDATE platform_papertrade_native_strategies SET strategy_id='Changed-010'"
                )


def _assert_forked_lease_refuses(lease, observed):
    import os
    import select
    import signal
    import warnings

    from custos.core.platform_process_identity import PlatformFenceError
    from custos.core.runtime_authority import RuntimeFenceStale

    def hold(lock, ready, release):
        with lock:
            ready.set()
            release.wait()

    def checkpoint():
        lease.checkpoint_papertrade_journal(observed)

    def signed_stop():
        with lease.papertrade_stop_action(None):
            raise AssertionError("forked lease admitted signed STOP")

    def read_strategy_id():
        return lease.papertrade_native_strategy_id

    def read_handoff_commit():
        return lease._handoff.require_platform_commit(lease._account.context)

    for lock, operation in (
        (lease._registry._mutex, checkpoint),
        (lease._state_lock, checkpoint),
        (lease._state_lock, signed_stop),
        (lease._state_lock, read_strategy_id),
        (lease._handoff._lock, read_handoff_commit),
    ):
        ready, release = threading.Event(), threading.Event()
        worker = threading.Thread(target=hold, args=(lock, ready, release))
        worker.start()
        read_end, write_end = os.pipe()
        pid = 0
        completed = False
        try:
            assert ready.wait(2)
            with warnings.catch_warnings():
                warnings.filterwarnings("ignore", category=DeprecationWarning, message=r".*fork.*")
                pid = os.fork()
            if pid == 0:
                try:
                    operation()
                except PlatformFenceError as error:
                    if error.reason_code == "platform_owner_stale":
                        os.write(write_end, b"refused")
                        os._exit(0)
                except RuntimeFenceStale as error:
                    if str(error) == "handoff account lease belongs to another process":
                        os.write(write_end, b"refused")
                        os._exit(0)
                os._exit(1)
            assert select.select([read_end], [], [], 2)[0], (
                f"forked {operation.__name__} waited on an inherited lock"
            )
            assert os.read(read_end, 7) == b"refused"
            completed = True
        finally:
            release.set()
            worker.join()
            os.close(read_end)
            os.close(write_end)
            if pid:
                if not completed:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                os.waitpid(pid, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "success",
        "mismatch",
        "regression",
        "revived",
        "cancel",
        "stop",
        "target_missing",
        "target_expiry_mismatch",
        "window_expires_during_stop",
        "native_session_mismatch",
        "native_expiry_mismatch",
        "cash_mismatch",
        "reward_unknown",
        "same_running_node",
        "same_running_node_regression",
        "same_running_node_stale_at_checkpoint",
        "same_running_node_expired_at_checkpoint",
        "legacy_keep_running",
        "platform_deploy_mounted",
        "platform_mount_dispose_failure",
    ],
)
async def test_held_papertrade_observation_drains_before_releasing_lock(
    signed_handoff_target,
    papertrade_platform_credential,
    papertrade_platform_artifact,
    flat_wallet,
    tmp_path,
    monkeypatch,
    case,
):
    import json

    from custos.core.local_runtime_state import RuntimeStoreIdentity
    from custos.core.platform_process_fence import PlatformProcessRegistry
    from custos.engines.nautilus import papertrade_platform_opening as opening
    from custos.engines.nautilus import production_preflight
    from custos.engines.nautilus.host import NtTradingNodeHost
    from custos.engines.nautilus.platform_account_identity import PlatformExecutionProcessFence
    from custos.engines.nautilus.production_handoff_chain import FinalizedSessionObservation
    from custos.local.production_vault import session_address

    handoff, owner, committed, store, verified = signed_handoff_target
    source = handoff.read_handoff_source(owner)
    authority = EngineLifecycleAuthority.from_verified_command(verified)
    registry = PlatformProcessRegistry.initialize(tmp_path / "platform", host_scope_id=uuid4())
    registry.register_store(store)
    fence = PlatformExecutionProcessFence(registry, store)
    began, read_started, stopping, allow_exit = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    events = []
    read_tasks = []
    proof_reads = []
    target = session_address(papertrade_platform_credential["api_secret"])
    expiry = 9000
    public = dict(
        flat_wallet,
        address=owner.wallet_address,
        indexedThroughBlock=111,
        indexedThroughTimestamp=210,
        sessionKeys=[[target, str(expiry)]],
        paper={"balance": "0", "staked": "0", "pendingBase": "0", "rewardDebt": "0"},
    )
    old = source.sessions[0].session_address
    if case == "revived":
        public["sessionKeys"].append([old, "9000"])
    elif case == "target_missing":
        public["sessionKeys"] = []
    elif case == "target_expiry_mismatch":
        public["sessionKeys"] = [[target, str(expiry - 1)]]
    elif case == "reward_unknown":
        del public["paper"]["pendingBase"]
    native = SimpleNamespace(
        account_source_healthy=True,
        reconciliation_complete=True,
        trading_covered_block=110,
        account_material_keccak256=production_preflight.flat_public_account_digest(public),
        source_block=110,
        source_timestamp=210,
        session_key_address="0x" + "e" * 40 if case == "native_session_mismatch" else target,
        session_key_expiry_raw=expiry - 1 if case == "native_expiry_mismatch" else expiry,
        positions=(),
        pending_client_order_ids=(),
        venue_operation_intent_ids=(),
        locked_raw=0,
        queued_raw=0,
        queue_node_count=0,
        consumable_debt_raw=0,
        balance_raw=int(public["balance"]) + (case == "cash_mismatch"),
        journal=RuntimeStoreIdentity(uuid4(), 4),
        checkpoint_revision=4,
        account_snapshot_keccak256="0x" + "a" * 64,
    )
    if case == "mismatch":
        native.account_material_keccak256 = "0x" + "c" * 64

    async def observe_chain(
        account, actual_source, block, timestamp, maximum_age, *, target_session
    ):
        proof_reads.append(block)
        assert target_session == target and target_session != old
        assert (account, actual_source) == (owner, source)
        assert (block, timestamp, maximum_age) == (
            committed.flat.finalized_block,
            committed.flat.finalized_timestamp,
            15,
        )
        assert handoff.observe(owner).lock_state == "held"
        if case == "regression":
            return FinalizedSessionObservation(block, "0x" + "e" * 64, timestamp, True, expiry)
        chain_time = 208 if case == "same_running_node_regression" and read_tasks else 209
        return FinalizedSessionObservation(109, "0x" + "e" * 64, chain_time, True, expiry)

    mounted = []
    permit_dispose = asyncio.Event()

    def build(
        account, journal, secret, leverage, window, *, execution_hold=None, risk_blocker=None
    ):
        assert account == owner
        assert handoff.observe(owner).lock_state == "held"
        assert secret == papertrade_platform_credential["api_secret"]
        assert (window.risk_increase_until, window.exit_until) == (212, 8000)
        if case.startswith("platform_"):
            assert execution_hold is hold
            assert risk_blocker is blocker
        journal.path.touch(mode=0o600)

        async def run():
            began.set()
            await stopping.wait()
            await allow_exit.wait()
            if case == "window_expires_during_stop":
                monkeypatch.setattr(opening.time, "time", lambda: window.risk_increase_until)
            assert handoff.observe(owner).lock_state == "held"
            events.append("exited")

        def dispose():
            assert events == (["exited"] if began.is_set() else [])
            assert handoff.observe(owner).lock_state == "held"
            if case == "platform_mount_dispose_failure" and not permit_dispose.is_set():
                raise RuntimeError("fixture disposal failed")
            events.append("disposed")

        snapshot = {
            "schema_version": 1,
            "journal_id": str(native.journal.store_id),
            "revision": native.journal.sequence,
            "owner": f"{owner.chain_id}:{owner.exchange}:{owner.wallet_address}:PAPERTRADE-001",
            "canonical_path": str(journal.path),
        }
        probe = SimpleNamespace(snapshot_json=lambda: json.dumps(snapshot))
        return SimpleNamespace(
            run_async=run,
            handle=lambda: SimpleNamespace(stop=stopping.set),
            dispose=dispose,
            test_probe=probe,
            cache=object(),
            portfolio=object(),
            add_strategy=mounted.append,
        )

    async def read(probe, running, account, journal, age, *, expected_session):
        await began.wait()
        assert not running.done()
        assert handoff.observe(owner).lock_state == "held"
        assert store.load_opening_gate_state_sync(authority) == "awaiting_release"
        assert expected_session == target
        read_tasks.append(running)
        read_started.set()
        if case == "cancel":
            await asyncio.Future()
        if case == "stop":
            await running
        return native, public

    async def open_preparation(value):
        assert value == authority
        return opening.PapertradeClosedOpening(registry, store, handoff, authority)

    monkeypatch.setattr(opening, "_require_direct_connection", lambda: None)
    monkeypatch.setattr(opening, "_observe_chain", observe_chain)
    monkeypatch.setattr(opening, "_build_native_node", build)
    monkeypatch.setattr(opening, "_native_journal_probe", lambda node: node.test_probe)
    monkeypatch.setattr(opening, "read_papertrade_observation", read)
    monkeypatch.setattr(fence, "open_papertrade_preparation", open_preparation)
    if case.startswith("platform_"):
        from decimal import Decimal
        from unittest.mock import AsyncMock

        from custos_toolkit.contracts import engine_profile

        from custos.core.execution_reservation_store import (
            PlatformOpeningGate,
            PlatformReservationStore,
        )
        from custos.core.fallback_breaker import FallbackBreaker, FallbackBreakerConfig
        from custos.core.order_reservation_boundary import RunnerReservationBoundary
        from custos.engines.nautilus.native_opening_inventory import NativeRuntimeArtifactIdentity
        from tests.test_nt_trading_node_host import _FactCapabilityReceipt, _FactEmitterStub

        monkeypatch.setattr(engine_profile, "ENGINE_PROFILE_ID", PAPERTRADE_HOLD_PROFILE_ID)
        hold = object()
        blocker = SimpleNamespace(freeze=lambda: None)
        monkeypatch.setattr(opening, "_new_native_execution_hold", lambda: hold, raising=False)
        monkeypatch.setattr(opening, "_new_native_risk_blocker", lambda: blocker)
        strategy = papertrade_platform_artifact.create_strategy()
        strategy.is_ready = lambda: True
        monkeypatch.setattr(opening, "_registered_native_strategy_id", lambda _: "Fixture-000")
        papertrade_platform_artifact.create_strategy = lambda: strategy
        capability = _FactCapabilityReceipt()
        capability.runner_id = verified.command.runner_id
        policy_id = uuid4()
        boundary = RunnerReservationBoundary(
            store=PlatformReservationStore(
                store, deployment_instance_id=authority.deployment_instance_id
            ),
            runtime_id=authority.deployment_instance_id,
            policy_id=policy_id,
            fallback_breaker=FallbackBreaker(
                FallbackBreakerConfig(Decimal("2000"), Decimal("3"), policy_id=policy_id)
            ),
            trading_mode="live",
            platform_opening_gate=PlatformOpeningGate(store, authority),
        )
        host = NtTradingNodeHost(
            tenant_id=verified.command.tenant_id,
            runner_id=str(verified.command.runner_id),
            runner_fact_emitter=_FactEmitterStub(),
            capability_receipt=capability,
            runner_safety_boundary_factory=lambda spec: boundary,
            platform_process_fence=fence,
            native_runtime_artifact_identity=NativeRuntimeArtifactIdentity("a" * 64, "0.64.0"),
        )
        attached = []

        def attach(instance, strategy, cache, facts, safety, **kwargs):
            assert not mounted and not began.is_set()
            assert safety is boundary and facts[0].venue == "PAPERTRADE"
            assert facts[0].currency == "USDC" and facts[1] is None
            assert store.load_opening_gate_state_sync(authority) == "awaiting_release"
            attached.append(strategy)

        monkeypatch.setattr(host, "_attach_runtime_bridges", attach)
        monkeypatch.setattr(host, "_apply_shutdown_policy", AsyncMock())
        monkeypatch.setattr(host, "_value_stop_boundary", lambda *args: (None, None))
        monkeypatch.setattr(host, "_position_dust_rows", lambda *args: [])
        instance = str(authority.deployment_instance_id)
        try:
            assert host.supports_venue("papertrade", "live")
            assert not host.supports_venue("papertrade", "sandbox")
            command = verified.command.to_runtime_spec().model_dump(mode="python")
            # This is outside EngineLifecycleAuthority, so use the stored signed value.
            command["strategy_id"] = str(uuid4())
            assert (
                await host.deploy(
                    command, papertrade_platform_credential, papertrade_platform_artifact
                )
                == instance
            )
            assert attached == mounted and len(mounted) == 1
            assert began.is_set() and not stopping.is_set()
            assert handoff.observe(owner).lock_state == "held"
            runtime = host._active_nodes[instance]
            assert runtime.task is read_tasks[0]
            assert str(host.runner_fact_deployments()[0].authority.strategy_id) == str(
                verified.command.to_runtime_spec().strategy_id
            )
            assert store.load_opening_gate_state_sync(authority) == "awaiting_release"
            if case == "platform_deploy_mounted":
                from copy import deepcopy

                from custos.core.opening_inventory_contract import (
                    PAPERTRADE_CAPTURE_API,
                    PAPERTRADE_CAPTURE_MODEL,
                    PAPERTRADE_CASH_MAPPING,
                    native_capture_token,
                    normalize_opening_inventory,
                )
                from custos.core.platform_process_identity import PlatformFenceError
                from custos.core.runner_fact import (
                    RunnerFactContractError,
                    RunnerStateAuthorityError,
                )
                from custos.core.runner_fact_producer import RunnerFactObservationRetired

                _, rejected = await host.runner_fact_opening_snapshot(instance)
                assert rejected["reasons"] == ["provider_unsupported"]
                assert instance not in host._opening_fact_reads
                capability.capability_manifest = {
                    "runner_fact_contracts": {
                        "risk": {
                            "opening_inventory": {
                                "schema_revision": 1,
                                "source_models": [PAPERTRADE_CAPTURE_MODEL],
                                "capture_apis": [PAPERTRADE_CAPTURE_API],
                                "mapping_revisions": [PAPERTRADE_CASH_MAPPING],
                                "runtime_artifact_digests": ["a" * 64],
                                "complete_models": [PAPERTRADE_CAPTURE_MODEL],
                            }
                        }
                    }
                }
                _, pending_inventory = await host.runner_fact_opening_snapshot(instance)
                assert pending_inventory["reasons"] == ["observation_pending"]
                await host._opening_fact_reads[instance][1]
                gate, inventory = await host.runner_fact_opening_snapshot(instance)
                assert gate == "awaiting_release" and inventory["inventory_complete"]
                assert inventory["native_capture"]["kind"] == "papertrade_flat"
                assert read_tasks == [runtime.task, runtime.task]
                lease = host._platform_process_leases[instance]
                lease.require_observed_account(inventory)
                fact_authority = host.runner_fact_deployments()[0].authority
                token = await host.runner_fact_observation_token(fact_authority)
                owner_proof = await host.runner_fact_opening_observation_owner(
                    fact_authority, token
                )
                owner_proof.require_inventory(inventory)
                tampered = deepcopy(inventory)
                tampered["native_capture"]["settlement_amount"] = "9999"
                digest = native_capture_token(
                    tampered["scope"]["source"], tampered["native_capture"]
                )
                for read in tampered["observations"].values():
                    read["capture_token"] = digest
                tampered["observations"]["balances"]["rows"][0].update(
                    total="9999", available="9999"
                )
                tampered["equity_binding"].update(amount="9999", capture_token=digest)
                assert (
                    normalize_opening_inventory(
                        tampered, authority=fact_authority, amount="9999", currency="USDC"
                    )
                    == tampered
                )
                with pytest.raises(RunnerStateAuthorityError, match="differs from the host read"):
                    owner_proof.require_inventory(tampered)
                for late_now, error in (
                    (212, RunnerFactObservationRetired),
                    (226, RunnerFactContractError),
                ):
                    with monkeypatch.context() as clock:
                        with pytest.raises(error):
                            with store.opening_control_action(
                                authority, observation_owner=owner_proof
                            ) as db:
                                db.execute(
                                    "CREATE TABLE fixture_late_papertrade_permission (value INTEGER)"
                                )
                                clock.setattr(opening.time, "time", lambda fixed=late_now: fixed)
                    with store._outbox._connect() as db:
                        assert (
                            db.execute(
                                "SELECT name FROM sqlite_master WHERE name='fixture_late_papertrade_permission'"
                            ).fetchone()
                            is None
                        )
                inventory["native_capture"]["native_journal_id"] = str(uuid4())
                with pytest.raises(PlatformFenceError, match="platform_storage_binding_differs"):
                    lease.require_observed_account(inventory)
            if case == "platform_mount_dispose_failure":
                allow_exit.set()
                with pytest.raises(RuntimeError, match="fixture disposal failed"):
                    await host.stop(instance)
                assert runtime.task.done()
                assert host._active_nodes[instance] is runtime
                assert handoff.observe(owner).lock_state == "held"
        finally:
            permit_dispose.set()
            allow_exit.set()
            await host.stop(instance)
            registry.close()
        assert events == ["exited", "disposed"]
        assert handoff.observe(owner).lock_state == "free"
        return
    if case.startswith("same_running_node") or case == "legacy_keep_running":
        from custos_toolkit.contracts import engine_profile

        monkeypatch.setattr(
            engine_profile,
            "ENGINE_PROFILE_ID",
            (
                "native-capture-darwin7-v1"
                if case == "legacy_keep_running"
                else PAPERTRADE_HOLD_PROFILE_ID
            ),
        )
        pending = await open_preparation(authority)
        pending.prepare(papertrade_platform_credential, artifact=papertrade_platform_artifact)
        try:
            if case == "legacy_keep_running":
                with pytest.raises(RuntimeAuthorityError, match="requires the Native hold"):
                    await pending.observe(keep_running=True)
                assert not read_tasks and not proof_reads
                return
            if case.endswith("_at_checkpoint"):
                checkpoint = opening.PlatformProcessLease.checkpoint_papertrade_journal
                stale = case == "same_running_node_stale_at_checkpoint"

                def delayed_checkpoint(lease, observed):
                    checkpoint(lease, observed)
                    monkeypatch.setattr(opening.time, "time", lambda: 226 if stale else 212)

                monkeypatch.setattr(
                    opening.PlatformProcessLease,
                    "checkpoint_papertrade_journal",
                    delayed_checkpoint,
                )
                allow_exit.set()
                with pytest.raises(
                    RuntimeAuthorityError if stale else opening.EngineDeploymentRefused,
                    match="witness expired" if stale else "execution window",
                ):
                    await pending.observe(keep_running=True)
                assert len(read_tasks) == len(proof_reads) == 1
                assert stopping.is_set()
                assert handoff.observe(owner).lock_state == "held"
                assert store.load_opening_gate_state_sync(authority) == "awaiting_release"
                return
            first = await pending.observe(keep_running=True)
            if case == "same_running_node_regression":
                allow_exit.set()
                with pytest.raises(RuntimeAuthorityError, match="evidence regressed"):
                    await pending.observe(keep_running=True)
            else:
                assert first == await pending.observe(keep_running=True)
                assert not stopping.is_set()
            assert len(read_tasks) == 2 and read_tasks[0] is read_tasks[1]
            assert len(proof_reads) == 2
            assert handoff.observe(owner).lock_state == "held"
            assert store.load_opening_gate_state_sync(authority) == "awaiting_release"
        finally:
            pending.request_stop()
            allow_exit.set()
            await pending.wait_for_stop()
            pending.close()
            registry.close()
        assert events == ["exited", "disposed"]
        assert handoff.observe(owner).lock_state == "free"
        return
    host = NtTradingNodeHost(platform_process_fence=fence)
    command = verified.command.to_runtime_spec().model_dump(mode="python")
    deployment = asyncio.create_task(
        host.deploy(command, papertrade_platform_credential, papertrade_platform_artifact)
    )
    stopped = None
    try:
        await asyncio.wait_for(read_started.wait(), 5)
        if case == "cancel":
            deployment.cancel()
        elif case == "stop":
            stopped = asyncio.create_task(host.stop(str(authority.deployment_instance_id)))
        await asyncio.wait_for(stopping.wait(), 5)
        assert not deployment.done()
        assert not events
        assert handoff.observe(owner).lock_state == "held"
    finally:
        allow_exit.set()
    from custos.core.engine_protocol import EngineDependencyUnavailable, EngineDeploymentRefused

    if case == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await deployment
    elif case == "window_expires_during_stop":
        with pytest.raises(EngineDeploymentRefused, match="execution window") as refusal:
            await deployment
        assert refusal.value.reason_code == "papertrade_execution_window_invalid"
    else:
        expected = "signed opening observation" if case == "success" else "venue evidence"
        with pytest.raises(EngineDependencyUnavailable, match=expected) as error:
            await deployment
        if case.startswith("target_"):
            assert "target session" in str(error.value.__cause__)
    if stopped is not None:
        await stopped
    assert events == ["exited", "disposed"]
    assert handoff.observe(owner).lock_state == "free"
    assert store.load_opening_gate_state_sync(authority) == "awaiting_release"
    registry.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["wallet", "scope", "permission", "key", "old_session"])
async def test_platform_target_credential_is_verified_before_build(
    signed_handoff_target,
    papertrade_platform_credential,
    papertrade_platform_artifact,
    tmp_path,
    monkeypatch,
    fault,
):
    from custos.core.engine_protocol import EngineDeploymentRefused
    from custos.core.platform_process_fence import PlatformProcessRegistry
    from custos.engines.nautilus import papertrade_platform_opening as opening
    from custos.engines.nautilus.host import NtTradingNodeHost
    from custos.engines.nautilus.platform_account_identity import PlatformExecutionProcessFence

    handoff, owner, _, store, verified = signed_handoff_target
    authority = EngineLifecycleAuthority.from_verified_command(verified)
    registry = PlatformProcessRegistry.initialize(tmp_path / "platform", host_scope_id=uuid4())
    registry.register_store(store)
    fence = PlatformExecutionProcessFence(registry, store)

    async def open_preparation(actual_authority):
        assert actual_authority == authority
        return opening.PapertradeClosedOpening(registry, store, handoff, authority)

    def refuse_build(*_args):
        pytest.fail("unverified credential must be refused before building Native")

    changes = {
        "wallet": {"api_key": "0x" + "7" * 40},
        "scope": {"scope_digest": "f" * 64},
        "permission": {"permission_scope": "read_only"},
        "key": {"api_secret": "malformed"},
    }
    if fault == "old_session":
        source = handoff.read_handoff_source(owner)

        def reuse_old_key(_secret):
            assert handoff.observe(owner).lock_state == "held"
            return source.sessions[0].session_address

        monkeypatch.setattr(opening, "session_address", reuse_old_key, raising=False)
    credential = {**papertrade_platform_credential, **changes.get(fault, {})}
    monkeypatch.setattr(fence, "open_papertrade_preparation", open_preparation)
    monkeypatch.setattr(opening, "_build_native_node", refuse_build)
    host = NtTradingNodeHost(platform_process_fence=fence)
    spec = verified.command.to_runtime_spec().model_dump(mode="python")
    try:
        with pytest.raises(EngineDeploymentRefused) as refusal:
            await host.deploy(spec, credential, papertrade_platform_artifact)
        assert refusal.value.reason_code == "papertrade_target_session_invalid"
        assert handoff.observe(owner).lock_state == "free"
        assert store.platform_process_snapshot(authority).current_owner_id is None
    finally:
        registry.close()


@pytest.mark.asyncio
async def test_platform_claim_failure_leaves_original_account_reclaimable(
    signed_handoff_target, papertrade_process_account, tmp_path, monkeypatch
):
    from custos.core.platform_process_fence import PlatformProcessRegistry

    handoff, owner, receipt, store, _ = signed_handoff_target
    registry = PlatformProcessRegistry.initialize(tmp_path / "platform", host_scope_id=uuid4())
    registry.register_store(store)

    def fail_binding(*_args):
        assert handoff.observe(owner).lock_state == "held"
        raise RuntimeError("injected binding failure")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_record_platform_process_binding", fail_binding)
        with pytest.raises(RuntimeError, match="injected binding failure"):
            registry.claim_closed(store, papertrade_process_account, handoff_registry=handoff)
    assert handoff.observe(owner).lock_state == "free"
    with registry.claim_closed(
        store, papertrade_process_account, handoff_registry=handoff
    ) as lease:
        assert lease.process_epoch == 2
        assert handoff.read_handoff_commit(owner) == receipt
    registry.close()


@pytest.mark.asyncio
async def test_cancelling_platform_claim_closes_original_account_after_worker_cleanup(
    signed_handoff_target, papertrade_process_account, tmp_path, monkeypatch
):
    from custos.core.platform_process_fence import PlatformProcessRegistry

    handoff, owner, _, store, _ = signed_handoff_target
    registry = PlatformProcessRegistry.initialize(tmp_path / "platform", host_scope_id=uuid4())
    registry.register_store(store)
    record = store._record_platform_process_binding
    entered, resume = threading.Event(), threading.Event()

    def wait_to_record(*args):
        entered.set()
        assert resume.wait(5)
        return record(*args)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_record_platform_process_binding", wait_to_record)
        task = asyncio.create_task(
            registry.claim_closed_async(store, papertrade_process_account, handoff_registry=handoff)
        )
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            assert handoff.observe(owner).lock_state == "held"
        finally:
            resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert handoff.observe(owner).lock_state == "free"
    with registry.claim_closed(store, papertrade_process_account, handoff_registry=handoff):
        assert handoff.observe(owner).lock_state == "held"
    registry.close()


@pytest.mark.asyncio
async def test_platform_process_loses_authority_if_original_lock_path_is_replaced(
    signed_handoff_target, papertrade_process_account, tmp_path
):
    from custos.core.platform_process_fence import PlatformProcessRegistry
    from custos.core.platform_process_identity import PlatformFenceError

    handoff, owner, _, store, _ = signed_handoff_target
    registry = PlatformProcessRegistry.initialize(tmp_path / "platform", host_scope_id=uuid4())
    registry.register_store(store)
    with registry.claim_closed(
        store, papertrade_process_account, handoff_registry=handoff
    ) as lease:
        lock = handoff.root / f"{owner.scope_digest}.lock"
        original = lock.rename(lock.with_suffix(".moved"))
        try:
            lock.touch(mode=0o600)
            with pytest.raises(PlatformFenceError, match="platform_handoff_account_unavailable"):
                lease.checkpoint()
        finally:
            original.replace(lock)
        lease.assert_current()
    assert handoff.observe(owner).lock_state == "free"
    registry.close()


@pytest.mark.asyncio
async def test_host_reap_retains_original_account_until_node_disposal_succeeds(
    signed_handoff_target, papertrade_process_account, tmp_path
):
    from custos.core.platform_process_fence import PlatformProcessRegistry
    from custos.engines.nautilus.host import NtTradingNodeHost

    handoff, owner, _, store, verified = signed_handoff_target
    registry = PlatformProcessRegistry.initialize(tmp_path / "platform", host_scope_id=uuid4())
    registry.register_store(store)
    host = NtTradingNodeHost()
    instance = str(verified.command.deployment_instance_id)
    terminated = asyncio.get_running_loop().create_future()
    terminated.set_result(None)
    can_dispose = False

    def dispose():
        assert handoff.observe(owner).lock_state == "held"
        if not can_dispose:
            raise RuntimeError("injected disposal failure")

    runtime = SimpleNamespace(task=terminated, node=SimpleNamespace(dispose=dispose))
    with registry.claim_closed(
        store, papertrade_process_account, handoff_registry=handoff
    ) as lease:
        host._platform_process_leases[instance] = lease
        host._active_nodes[instance] = runtime
        host._on_node_task_done(instance, terminated)
        assert host._active_nodes[instance] is runtime
        assert handoff.observe(owner).lock_state == "held"
        can_dispose = True
        host._on_node_task_done(instance, terminated)
        assert instance not in host._active_nodes
        assert instance not in host._platform_process_leases
        assert handoff.observe(owner).lock_state == "free"
    registry.close()


@pytest.mark.asyncio
async def test_platform_opening_cannot_create_an_unregistered_account_lock(
    commitment_material, monkeypatch
):
    from custos.core.engine_lifecycle import EngineLifecycleBlocked
    from custos.engines.nautilus import platform_account_identity

    registry, owner, prepared, _ = commitment_material
    request = registry.read_handoff(owner)
    other = replace(owner, wallet_address="0x" + "9" * 40)
    context = platform_opening_context(other, request, prepared)
    verified = SimpleNamespace(
        command=SimpleNamespace(**asdict(context.authority)),
        command_fingerprint=context.command_fingerprint,
    )
    store = SimpleNamespace(platform_process_snapshot=lambda _: SimpleNamespace(context=context))
    monkeypatch.setattr(platform_account_identity, "load_production_service_identity", object)
    monkeypatch.setattr(platform_account_identity, "open_production_registry", lambda _: registry)
    assert registry.observe(other).lock_state == "absent"
    with pytest.raises(EngineLifecycleBlocked, match="host handoff could not be verified"):
        await platform_account_identity.verify_production_papertrade_opening(store, verified)
    assert registry.observe(other).lock_state == "absent"


def test_commit_atomically_transfers_control_and_replays_the_original_receipt(
    commitment_material, monkeypatch
):
    registry, owner, prepared, source_registration = commitment_material
    with registry.account_guard(owner) as guard:
        checkpoint = guard.prepare_handoff()
        assert checkpoint.committed is None
        result = guard.commit_handoff(checkpoint, prepared, flat_witness(), maximum_age=15)
        assert result.target_authorization_epoch == source_registration.authorization_epoch + 1
        assert result.request.target_control == "platform"
        assert result.request.target_run_id == checkpoint.source.request.target_run_id

    reopened = RuntimeAuthorityRegistry.open(registry.root, identity_probe=probe)
    assert reopened.read(owner) == source_registration
    assert reopened.read_handoff_commit(owner) == result
    monkeypatch.setattr("custos.core.local_runtime_state.time.time", lambda: 1000)
    with reopened.account_guard(owner) as guard:
        checkpoint = guard.prepare_handoff()
        assert checkpoint.committed == result
        assert guard.commit_handoff(checkpoint, prepared, flat_witness(), maximum_age=15) == result
        with pytest.raises(RuntimeAuthorityError, match="another prepared receipt"):
            guard.commit_handoff(
                checkpoint,
                replace(prepared, prepared_receipt_sha256="a" * 64),
                flat_witness(),
                maximum_age=15,
            )

    with reopened.account_guard(owner) as guard:
        with pytest.raises(RuntimeAuthorityError, match="requires target admission"):
            guard.prepare_claim(
                run_id=result.request.target_run_id,
                permit_digest="f" * 64,
                expected_authorization_epoch=result.target_authorization_epoch,
                control_source="platform",
            )
    with reopened.account_guard(owner) as guard:
        with pytest.raises(RuntimeAuthorityError, match="requires target admission"):
            guard.prepare_claim(
                run_id=result.request.source_run_id,
                permit_digest="a" * 64,
                expected_authorization_epoch=source_registration.authorization_epoch,
            )


@pytest.mark.parametrize("fault", ["source", "boundary", "floor", "expired", "lock", "rollback"])
def test_rejected_handoff_commit_never_advances_schema_or_authority(
    commitment_material, monkeypatch, fault
):
    from custos.core import local_runtime_state

    registry, owner, prepared, source_registration = commitment_material
    witness = flat_witness()
    if fault == "boundary":
        prepared = replace(prepared, source_boundary_sha256="e" * 64)
    if fault == "floor":
        witness = replace(witness, native_block=106)
    if fault in ("expired", "rollback"):
        original = local_runtime_state.persist_handoff_commit

        def write_then_fail(connection, receipt):
            original(connection, receipt)
            if fault == "expired":
                monkeypatch.setattr(local_runtime_state.time, "time", lambda: 216)
            else:
                raise RuntimeAuthorityError("ownership commit interrupted")

        monkeypatch.setattr(local_runtime_state, "persist_handoff_commit", write_then_fail)
    with registry.account_guard(owner) as guard:
        checkpoint = guard.prepare_handoff()
        if fault == "source":
            with sqlite3.connect(registry.path) as connection:
                connection.execute("UPDATE account_authority SET stores=stores || ' '")
        if fault == "lock":
            lock = registry.root / f"{owner.scope_digest}.lock"
            lock.rename(lock.with_suffix(".old"))
            lock.touch(mode=0o600)
        with pytest.raises(RuntimeAuthorityError):
            guard.commit_handoff(checkpoint, prepared, witness, maximum_age=15)
    assert registry.read_handoff_commit(owner) is None
    assert registry.read(owner) == source_registration
    with sqlite3.connect(registry.path) as connection:
        assert connection.execute("SELECT schema_version FROM registry_meta").fetchone()[0] == 5


@pytest.mark.parametrize("committed_before_kill", [False, True])
def test_ownership_commit_recovers_across_sigkill(commitment_material, committed_before_kill):
    import os
    import signal

    from custos.core import local_runtime_state

    registry, owner, prepared, source_registration = commitment_material
    child = os.fork()
    if child == 0:
        try:
            if not committed_before_kill:
                write = local_runtime_state.persist_handoff_commit

                def insert_and_kill(connection, receipt):
                    write(connection, receipt)
                    signal.raise_signal(signal.SIGKILL)

                local_runtime_state.persist_handoff_commit = insert_and_kill
            with registry.account_guard(owner) as guard:
                checkpoint = guard.prepare_handoff()
                guard.commit_handoff(checkpoint, prepared, flat_witness(), maximum_age=15)
            signal.raise_signal(signal.SIGKILL)
        except BaseException:
            os._exit(1)
        os._exit(2)

    _, status = os.waitpid(child, 0)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
    reopened = RuntimeAuthorityRegistry.open(registry.root, identity_probe=probe)
    assert reopened.read(owner) == source_registration
    assert reopened.observe(owner).lock_state == "free"
    record = reopened.read_handoff_commit(owner)
    assert (record is not None) is committed_before_kill
    with reopened.account_guard(owner) as guard:
        checkpoint = guard.prepare_handoff()
        assert checkpoint.committed == record


def _platform_return_receipt(committed):
    import hashlib

    from custos.core.platform_papertrade_stop import PlatformPapertradeStopWitness
    from custos.core.runtime_handoff import SourceSessionWitness, SourceStopWitness
    from custos.core.runtime_return_commit import PlatformReturnCommitReceipt
    from custos.local.platform_return_authorization import PlatformReturnDocumentV1

    source = PlatformPapertradeStopWitness(
        deployment_instance_id=committed.request.target_run_id,
        owner_id=uuid4(),
        process_epoch=2,
        store_id=uuid4(),
        store_sequence=9,
        account_scope=committed.request.account_scope,
        handoff_commit_sha256=hashlib.sha256(committed.canonical_payload().encode()).hexdigest(),
        stop_fingerprint="d" * 64,
        stop_generation=2,
        stopped_at_unix=211,
        flat=SourceStopWitness(
            SourceSessionWitness("0x" + "b" * 40, uuid4(), 9, "0x" + "a" * 64, 110, 210),
            111,
        ),
    )
    doc = PlatformReturnDocumentV1.model_validate(
        {
            "schema_version": "alephain.crucible.runtime-handoff-return.v1",
            "return_transfer_id": str(uuid4()),
            "tenant_id": committed.prepared.tenant_id,
            "runner_id": str(committed.prepared.target_runner_id),
            "control_registry_id": str(committed.request.control_registry_id),
            "account_scope": source.account_scope,
            "source": {
                "deployment_instance_id": str(source.deployment_instance_id),
                "authorization_epoch": committed.target_authorization_epoch,
                "handoff_commit_sha256": source.handoff_commit_sha256,
                "stop_witness_sha256": hashlib.sha256(source.canonical_document()).hexdigest(),
            },
            "target": {
                "run_id": str(uuid4()),
                "authorization_epoch": committed.target_authorization_epoch + 1,
                "manifest_sha256": "b" * 64,
                "permit_sha256": "c" * 64,
            },
            "issued_at_unix": 211,
            "expires_at_unix": 290,
        }
    )
    flat = replace(
        flat_witness(),
        native_block=113,
        native_covered_block=113,
        native_timestamp=213,
        public_block=113,
        public_timestamp=213,
        finalized_block=112,
        finalized_timestamp=212,
    )
    return PlatformReturnCommitReceipt(doc, "d" * 64, source, flat, 213)


@pytest.mark.asyncio
async def test_platform_return_replaces_only_the_approved_local_authority(
    signed_handoff_target, tmp_path, monkeypatch
):
    import json
    from pathlib import Path
    from uuid import UUID

    from custos.core.local_runtime_state import BoundRuntimeStore, RuntimeStorageBindings
    from custos.core.runtime_handoff import RuntimeHandoffConflict, require_unused_transfer_id

    registry, owner, committed, store, original_command = signed_handoff_target
    old = registry.read(owner)
    assert old is not None
    context = store.platform_process_snapshot(
        EngineLifecycleAuthority.from_verified_command(original_command)
    ).context
    receipt = _platform_return_receipt(committed)
    doc = receipt.authorization
    monkeypatch.setattr("custos.core.local_runtime_state.time.time", lambda: 213)
    with registry.account_guard(owner, require_registered=True) as guard:
        checkpoint = guard.prepare_handoff()
        assert (
            guard.commit_platform_return(
                checkpoint, receipt, revalidate=lambda: None, maximum_age=15
            )
            == receipt
        )
        assert guard.read_platform_return(doc.return_transfer_id) == receipt
        with pytest.raises(RuntimeAuthorityError, match="source must be retired"):
            guard.verify_platform_handoff_opening(context)

    reopened = RuntimeAuthorityRegistry.open(registry.root, identity_probe=probe)
    assert reopened.read_handoff_commit(owner) is None
    pending = reopened.read(owner)
    assert pending is not None
    assert pending.phase == "return_pending" and pending.owner_id is None
    assert pending.authorization_epoch == doc.target.authorization_epoch
    assert pending.process_generation == old.process_generation
    assert reopened.read_platform_return(owner, doc.return_transfer_id) == receipt

    with reopened._transaction() as connection:
        (history,) = connection.execute(
            "SELECT outbound_archive FROM runtime_platform_returns"
        ).fetchone()
        archive = json.loads(history)
        assert archive["runtime_handoff_commit"]["receipt"] == committed.canonical_payload()
        assert archive["account_authority"]["run_id"] == str(old.run_id)
        for used in (committed.request.transfer_id, doc.return_transfer_id):
            with pytest.raises(RuntimeHandoffConflict, match="already archived"):
                require_unused_transfer_id(connection, used)
    old_stores = json.loads(archive["account_authority"]["stores"])
    stale = RuntimeStorageBindings(
        *(
            BoundRuntimeStore(Path(old_stores[role]["path"]), UUID(old_stores[role]["store_id"]))
            for role in ("state", "journal")
        )
    )
    fresh = stores(tmp_path / "returned")
    claim = dict(
        run_id=doc.target.run_id,
        permit_digest=doc.target.permit_sha256,
        expected_authorization_epoch=doc.target.authorization_epoch,
    )
    with pytest.raises(RuntimeAuthorityError, match="recovery authorization differs"):
        reopened.claim(owner, **(claim | {"run_id": old.run_id}), stores=fresh)
    with pytest.raises(RuntimeStorageUnavailable, match="cannot reuse its archived stores"):
        reopened.claim(owner, **claim, stores=stale)
    platform_journal = tmp_path / "former-platform-journal.identity"
    platform_journal_id = receipt.source.flat.checkpoint.journal_id
    platform_journal.write_text(f"{platform_journal_id}:10")
    with pytest.raises(RuntimeStorageUnavailable, match="cannot reuse its archived stores"):
        reopened.claim(
            owner,
            **claim,
            stores=RuntimeStorageBindings(
                fresh.state, BoundRuntimeStore(platform_journal, platform_journal_id)
            ),
        )
    lease = reopened.claim(owner, **claim, stores=fresh)
    assert lease.fence.process_generation == old.process_generation + 1
    assert lease.fence.authorization_epoch == doc.target.authorization_epoch
    lease.close()
    with reopened.claim(owner, **claim, stores=fresh) as recovered:
        assert recovered.fence.process_generation == old.process_generation + 2
        assert recovered.fence.authorization_epoch == doc.target.authorization_epoch


@pytest.mark.parametrize("after_commit", [False, True])
def test_platform_return_recovers_when_killed_at_commit(
    commitment_material, monkeypatch, after_commit
):
    import os
    import signal

    registry, owner, prepared, old = commitment_material
    with registry.account_guard(owner) as guard:
        committed = guard.commit_handoff(
            guard.prepare_handoff(), prepared, flat_witness(), maximum_age=15
        )
    receipt = _platform_return_receipt(committed)
    monkeypatch.setattr("custos.core.local_runtime_state.time.time", lambda: 213)
    child = os.fork()
    if child == 0:
        try:

            def validate():
                nonlocal calls
                calls += 1
                if calls == 2 and not after_commit:
                    signal.raise_signal(signal.SIGKILL)

            calls = 0
            with registry.account_guard(owner) as guard:
                guard.commit_platform_return(
                    guard.prepare_handoff(), receipt, revalidate=validate, maximum_age=15
                )
            signal.raise_signal(signal.SIGKILL)
        except BaseException:
            os._exit(1)
        os._exit(2)
    _, status = os.waitpid(child, 0)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
    reopened = RuntimeAuthorityRegistry.open(registry.root, identity_probe=probe)
    assert reopened.observe(owner).lock_state == "free"
    if after_commit:
        assert reopened.read(owner).phase == "return_pending"
        assert reopened.read_handoff_commit(owner) is None
        assert (
            reopened.read_platform_return(owner, receipt.authorization.return_transfer_id)
            == receipt
        )
    else:
        assert reopened.read(owner) == old
        assert reopened.read_handoff_commit(owner) == committed
        assert (
            reopened.read_platform_return(owner, receipt.authorization.return_transfer_id) is None
        )
        with sqlite3.connect(reopened.path) as connection:
            assert connection.execute("SELECT schema_version FROM registry_meta").fetchone()[0] == 6


def test_production_status_shows_the_committed_target(commitment_material, monkeypatch, capsys):
    import json
    from types import SimpleNamespace

    from custos.cli.subcommands import main
    from custos.local import manifest, production_identity

    registry, owner, prepared, original = commitment_material
    with registry.account_guard(owner) as guard:
        receipt = guard.commit_handoff(
            guard.prepare_handoff(), prepared, flat_witness(), maximum_age=15
        )
    monkeypatch.setattr(production_identity, "load_production_service_identity", object)
    monkeypatch.setattr(production_identity, "read_system_file", lambda _: b"fixture")
    monkeypatch.setattr(production_identity, "open_production_registry", lambda *_, **__: registry)
    monkeypatch.setattr(
        manifest,
        "parse_local_manifest",
        lambda _: SimpleNamespace(account_identity=owner, run_id=original.run_id),
    )
    assert main(["local", "production-status", "--run-manifest", "/fixture"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "transferred"
    assert output["control_source"] == "platform"
    assert output["registered_run_id"] == str(receipt.request.target_run_id)
    assert output["authorization_epoch"] == receipt.target_authorization_epoch
    assert output["process_generation"] is None
