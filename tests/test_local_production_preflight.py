"""Refusals at the production identity and read-only venue boundaries."""

import json
import os
import time
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest

from custos.core.execution_events import ExecutionEventStore
from custos.core.local_runtime_state import RuntimeAuthorityRegistry
from custos.core.runtime_authority import (
    RuntimeAccountOccupied,
    RuntimeFenceStale,
    RuntimeStorageUnavailable,
)
from tests.test_local_permit import materials
from tests.test_local_runtime_state import probe, stores
from tests.test_runtime_authority import account


@pytest.fixture
def production_state(tmp_path, monkeypatch):
    from custos.local import production_identity

    root = tmp_path.resolve() / "state"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(production_identity, "PRODUCTION_STATE_ROOT", root, raising=False)
    monkeypatch.setattr(production_identity, "system_path", lambda path, **options: path)
    return root


@pytest.mark.parametrize("child", [False, True])
def test_simulation_initializer_refuses_production_state(production_state, child):
    from custos.cli.subcommands.local import _simulation_init

    state = production_state / "simulation" if child else production_state
    if not child:
        production_state.rmdir()
    assert _simulation_init(SimpleNamespace(state_root=state)) == 1
    assert not state.exists()


def test_simulation_initializer_reserves_macos_case_aliases(production_state):
    from custos.cli.subcommands.local import _simulation_init

    production_state.rmdir()
    alias = production_state.with_name(production_state.name.upper())
    assert _simulation_init(SimpleNamespace(state_root=alias)) == 1
    assert not alias.exists()


@pytest.mark.parametrize("child", [False, True])
def test_simulation_host_does_not_open_production_state(production_state, child):
    from custos.engines.nautilus.local_host import open_simulation_registry

    state = production_state / "simulation" if child else production_state
    if child:
        state.mkdir(mode=0o700)
    RuntimeAuthorityRegistry.initialize(
        state / "control",
        identity_probe=lambda path: ExecutionEventStore.open(path).identity(),
    )
    with pytest.raises(ValueError, match="production"):
        open_simulation_registry(state)


def test_simulation_control_symlink_cannot_open_production_registry(production_state):
    from custos.engines.nautilus.local_host import open_simulation_registry

    production = RuntimeAuthorityRegistry.initialize(
        production_state / "control",
        identity_probe=lambda path: ExecutionEventStore.open(path).identity(),
    )
    simulation = production_state.parent / "simulation"
    simulation.mkdir(mode=0o700)
    (simulation / "control").symlink_to(production.root, target_is_directory=True)
    with pytest.raises(ValueError, match="production"):
        open_simulation_registry(simulation)


def test_production_refuses_missing_registry_without_creating_one(production_state):
    from custos.local.production_identity import open_production_registry

    with pytest.raises(RuntimeStorageUnavailable, match="registered|control"):
        open_production_registry(
            SimpleNamespace(control_registry_id=uuid4(), service_uid=os.getuid())
        )
    assert not list(production_state.iterdir())


def test_production_status_samples_lock_and_registration_without_credentials(
    production_state,
    monkeypatch,
    capsys,
):
    from custos.cli.subcommands import main
    from custos.local import production_identity

    manifest, _, _, _, _ = materials(production_state.parent / "manifest-fixture")
    registry = RuntimeAuthorityRegistry.initialize(
        production_state / "control", identity_probe=probe
    )
    profile = SimpleNamespace(control_registry_id=registry.registry_id, service_uid=os.getuid())
    monkeypatch.setattr(production_identity, "load_production_service_identity", lambda: profile)
    monkeypatch.setattr(production_identity, "read_system_file", lambda path: path.read_bytes())
    run = production_state / "run.json"
    run.write_bytes(manifest.canonical_bytes())
    arguments = ["local", "production-status", "--run-manifest", str(run)]
    assert main(arguments) == 0
    unregistered = json.loads(capsys.readouterr().out)
    assert unregistered["status"] == "unregistered"
    assert unregistered["account_lock"] == "absent"
    assert unregistered["requested_run_id"] == str(manifest.run_id)
    with registry.account_guard(manifest.account_identity):
        assert main(arguments) == 0
        preparing = json.loads(capsys.readouterr().out)
        assert preparing["status"] == "occupied"
        assert preparing["registered_run_id"] is None


def test_production_requires_admin_pinned_registry_identity(production_state):
    from custos.local.production_identity import open_production_registry

    original = RuntimeAuthorityRegistry.initialize(
        production_state / "control",
        identity_probe=lambda path: ExecutionEventStore.open(path).identity(),
    )
    with pytest.raises(RuntimeStorageUnavailable, match="identity"):
        open_production_registry(
            SimpleNamespace(control_registry_id=uuid4(), service_uid=os.getuid())
        )
    registry = open_production_registry(
        SimpleNamespace(control_registry_id=original.registry_id, service_uid=os.getuid())
    )
    assert registry.registry_id == original.registry_id
    assert registry.root == production_state / "control"


def test_production_refuses_alternate_control_directory(production_state):
    from custos.local.production_identity import open_production_registry

    replacement = RuntimeAuthorityRegistry.initialize(
        production_state / "other",
        identity_probe=lambda path: ExecutionEventStore.open(path).identity(),
    )
    (production_state / "control").symlink_to(replacement.root, target_is_directory=True)
    with pytest.raises(RuntimeStorageUnavailable, match="control"):
        open_production_registry(
            SimpleNamespace(control_registry_id=replacement.registry_id, service_uid=os.getuid())
        )


def test_production_preparation_proves_signed_epoch_without_claiming_lease(tmp_path):
    manifest, _, _, verifier, args = materials(tmp_path)
    registry = RuntimeAuthorityRegistry.open(tmp_path / "control", identity_probe=lambda _: None)
    with registry.account_guard(account()) as guard:
        authorization, recovering = verifier.prepare_run(
            registry=registry,
            guard=guard,
            account=account(),
            run_id=manifest.run_id,
            manifest_bytes=args["manifest_bytes"],
            signed_permit_bytes=args["signed_permit_bytes"],
            now=args["now"],
        )
        assert authorization.checkpoint.authorization_epoch == 1
        assert recovering is False
        assert registry.read(account()) is None
        with pytest.raises(RuntimeAccountOccupied):
            with registry.account_guard(account()):
                pytest.fail("another owner reached guarded preparation")
    assert registry.read(account()) is None


def test_production_preparation_refuses_signed_wrong_epoch(tmp_path):
    manifest, _, _, verifier, args = materials(tmp_path, permit_changes={"authorization_epoch": 2})
    registry = RuntimeAuthorityRegistry.open(tmp_path / "control", identity_probe=lambda _: None)
    with registry.account_guard(account()) as guard:
        with pytest.raises(ValueError, match="prepared runtime authority"):
            verifier.prepare_run(
                registry=registry,
                guard=guard,
                account=account(),
                run_id=manifest.run_id,
                manifest_bytes=args["manifest_bytes"],
                signed_permit_bytes=args["signed_permit_bytes"],
                now=args["now"],
            )
    assert registry.read(account()) is None


def test_observation_cannot_finish_with_replaced_account_lock(tmp_path):
    manifest, _, _, verifier, args = materials(tmp_path)
    registry = RuntimeAuthorityRegistry.open(tmp_path / "control", identity_probe=lambda _: None)
    with registry.account_guard(account()) as guard:
        authorization, _ = verifier.prepare_run(
            registry=registry,
            guard=guard,
            account=account(),
            run_id=manifest.run_id,
            manifest_bytes=args["manifest_bytes"],
            signed_permit_bytes=args["signed_permit_bytes"],
            now=args["now"],
        )
        guard.require_current(authorization.checkpoint)
        (registry.root / f"{account().scope_digest}.lock").unlink()
        with registry.account_guard(account()):
            with pytest.raises(RuntimeStorageUnavailable, match="no longer names"):
                guard.require_current(authorization.checkpoint)


def test_recovery_preparation_keeps_original_stores_and_rechecks_the_state_floor(tmp_path):
    from custos.local.authorization import local_permit_digest

    manifest, _, _, verifier, args = materials(tmp_path)
    registry = RuntimeAuthorityRegistry.open(tmp_path / "control", identity_probe=probe)
    bindings = stores(tmp_path / "existing")
    with registry.claim(
        account(),
        run_id=manifest.run_id,
        permit_digest=local_permit_digest(args["signed_permit_bytes"]),
        expected_authorization_epoch=0,
        stores=bindings,
    ):
        registered = registry.read(account())
    with registry.account_guard(account()) as guard:
        authorization, recovering = verifier.prepare_run(
            registry=registry,
            guard=guard,
            account=account(),
            run_id=manifest.run_id,
            manifest_bytes=args["manifest_bytes"],
            signed_permit_bytes=args["signed_permit_bytes"],
            now=args["now"],
        )
        checkpoint = authorization.checkpoint
        assert recovering is True
        assert checkpoint.state.store_id == bindings.state.store_id
        assert checkpoint.journal.store_id == bindings.journal.store_id
        assert registry.read(account()).process_generation == registered.process_generation
        guard.require_current(checkpoint)
        bindings.state.path.write_text(f"{bindings.state.store_id}:5")
        with pytest.raises(RuntimeFenceStale, match="changed after preparation"):
            guard.require_current(checkpoint)


def test_current_uid_cannot_act_as_both_operator_and_daemon():
    from custos.local.production_identity import require_separate_uids

    with pytest.raises(ValueError, match="distinct"):
        require_separate_uids(os.getuid(), os.getuid())


def test_readable_signer_file_does_not_prove_isolation(tmp_path):
    from custos.local.production_identity import require_inaccessible_signer

    key = tmp_path / "test-key"
    key.write_bytes(b"fixture")
    with pytest.raises(ValueError, match="open management"):
        require_inaccessible_signer(key)


def test_missing_signer_file_does_not_prove_isolation(tmp_path):
    from custos.local.production_identity import require_inaccessible_signer

    with pytest.raises(ValueError, match="denial"):
        require_inaccessible_signer(tmp_path / "missing")


def test_fixture_secp256k1_key_maps_to_public_evm_address():
    from custos.local.production_vault import session_address

    assert session_address("0x" + "0" * 63 + "1") == "0x7e5f4552091a69125d5dfcb7b8c2659029395bdf"
    with pytest.raises(ValueError, match="session key"):
        session_address("0x" + "0" * 64)


def test_session_expiry_requires_strict_room_through_exit_window():
    from custos.engines.nautilus.production_preflight import session_covers_exit

    key = "0x" + "1" * 40
    end = 1_796_030_700
    assert not session_covers_exit({key: end}, key, end)
    assert session_covers_exit({key: end}, key, end - 1)
    assert not session_covers_exit({}, key, end)


@pytest.fixture
def flat_wallet():
    return {
        "address": "0x" + "2" * 40,
        "accountRevision": 1,
        "indexedThroughBlock": 123,
        "indexedThroughTimestamp": 1_796_030_700,
        "walletRevision": 22,
        "queueRevision": "0",
        "sessionKeys": [["0x" + "a" * 40, "1796037900"]],
        "balance": "100",
        "queued": "0",
        "locked": "0",
        "consumableDebt": "0",
        "funds": {
            "reservedBalance": "0",
            "reservedQueued": "0",
            "availableBalance": "100",
            "availableQueued": "0",
        },
        "openPositions": [],
        "operations": [],
        "lifetime": {},
        "paper": {},
        "queueNodeCount": 0,
    }


def test_independent_streams_match_material_while_coverage_counters_can_differ(flat_wallet):
    from custos.engines.nautilus.production_preflight import flat_public_account_digest

    another = {
        **flat_wallet,
        "accountRevision": 45,
        "indexedThroughBlock": 125,
        "indexedThroughTimestamp": 1_796_030_702,
    }
    assert flat_public_account_digest(flat_wallet) == flat_public_account_digest(another)


@pytest.mark.parametrize("difference", ["session", "funds"])
def test_equal_coverage_does_not_join_different_account_contents(flat_wallet, difference):
    from custos.engines.nautilus.production_preflight import flat_public_account_digest

    another = deepcopy(flat_wallet)
    if difference == "session":
        another["sessionKeys"] = []
    else:
        another["funds"].update(reservedBalance="20", availableBalance="80")
    assert flat_public_account_digest(flat_wallet) != flat_public_account_digest(another)


def test_invalid_public_available_amount_is_refused(flat_wallet):
    from custos.engines.nautilus.production_preflight import flat_public_account_digest

    flat_wallet["funds"]["availableBalance"] = "101"
    with pytest.raises(ValueError, match="disagree with reservations"):
        flat_public_account_digest(flat_wallet)


def test_public_pending_operations_cannot_pass_initial_admission(flat_wallet):
    from custos.engines.nautilus.production_preflight import flat_public_account_digest

    flat_wallet["operations"] = [[1]]
    assert flat_public_account_digest(flat_wallet) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["funds", "session", "positions", None])
async def test_public_startup_rechecks_conditions_before_store_creation(
    monkeypatch,
    flat_wallet,
    failure,
):
    from custos.engines.nautilus import production_preflight
    from custos.engines.nautilus.production_startup import prepare_production_startup

    now = int(time.time())
    flat_wallet["indexedThroughTimestamp"] = now
    key = "0x" + "a" * 40
    flat_wallet["sessionKeys"] = [[key, str(now + 7201)]]
    if failure == "funds":
        flat_wallet.update(balance="0")
        flat_wallet["funds"]["availableBalance"] = "0"
    elif failure == "session":
        flat_wallet["sessionKeys"] = [[key, str(now + 7200)]]
    elif failure == "positions":
        flat_wallet["openPositions"] = [[1]]
    monkeypatch.setattr(production_preflight, "_public_wallet", lambda _: flat_wallet)
    authorization = SimpleNamespace(
        manifest=SimpleNamespace(
            account=SimpleNamespace(wallet_address=flat_wallet["address"]),
            data_policy=SimpleNamespace(max_account_age_seconds=15),
            limits=SimpleNamespace(max_order_margin_usd="0.000000000000000100"),
        ),
        execution_window=SimpleNamespace(exit_until=now + 7200),
        checkpoint=SimpleNamespace(platform_return=None),
    )
    if failure is not None:
        with pytest.raises(ValueError, match="production startup"):
            await prepare_production_startup(authorization, key, recovering=False)
        return
    startup = await prepare_production_startup(authorization, key, recovering=False)
    assert startup.flat_material_digest == production_preflight.flat_public_account_digest(
        flat_wallet
    )
    assert not startup.admitted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", [None, "old_chain_session", "old_public_session", "new_session_expiry", "index_behind"]
)
async def test_returned_local_startup_rechecks_both_sessions(flat_wallet, monkeypatch, fault):
    from custos.engines.nautilus import production_preflight, production_startup
    from custos.engines.nautilus.production_handoff_chain import FinalizedSessionObservation

    now = int(time.time())
    target_session = "0x" + "a" * 40
    old_session = "0x" + "b" * 40
    exit_until = now + 7200
    flat_wallet["indexedThroughTimestamp"] = now
    flat_wallet["indexedThroughBlock"] = 105 if fault != "index_behind" else 103
    flat_wallet["sessionKeys"] = [[target_session, str(exit_until + 1)]]
    if fault == "old_public_session":
        flat_wallet["sessionKeys"].append([old_session, str(exit_until + 1)])
    selected_account = object()

    def chain(actual, **kwargs):
        assert actual is selected_account
        assert kwargs == {
            "addresses": {old_session},
            "minimum_block": 100,
            "minimum_timestamp": now - 10,
            "maximum_age": 15,
            "target_session": target_session,
        }
        return FinalizedSessionObservation(
            104,
            "0x" + "a" * 64,
            now - 1,
            fault != "old_chain_session",
            exit_until if fault == "new_session_expiry" else exit_until + 1,
        )

    returned = SimpleNamespace(
        authorization=SimpleNamespace(target=SimpleNamespace(authorization_epoch=3)),
        source=SimpleNamespace(
            flat=SimpleNamespace(checkpoint=SimpleNamespace(session_address=old_session))
        ),
        flat=SimpleNamespace(finalized_block=100, finalized_timestamp=now - 10),
    )
    authorization = SimpleNamespace(
        manifest=SimpleNamespace(
            account=SimpleNamespace(wallet_address=flat_wallet["address"]),
            account_identity=selected_account,
            data_policy=SimpleNamespace(max_account_age_seconds=15),
            limits=SimpleNamespace(max_order_margin_usd="0.000000000000000100"),
        ),
        checkpoint=SimpleNamespace(platform_return=returned, authorization_epoch=3),
        execution_window=SimpleNamespace(exit_until=exit_until),
    )
    monkeypatch.setattr(production_startup, "observe_old_sessions_on_chain", chain)
    monkeypatch.setattr(production_preflight, "_public_wallet", lambda _: flat_wallet)
    result = production_startup.prepare_production_startup(
        authorization, target_session, recovering=False
    )
    if fault is not None:
        with pytest.raises(ValueError, match="production return"):
            await result
    else:
        startup = await result
        assert startup.minimum_block == 105 and not startup.admitted
