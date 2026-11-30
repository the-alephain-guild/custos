"""Durable drain ownership and retry behavior for a dedicated venue account."""

import sqlite3
from dataclasses import replace
from uuid import uuid4

import pytest

from custos.core.local_runtime_state import RuntimeAuthorityRegistry
from custos.core.runtime_authority import (
    RuntimeAuthorityError,
    RuntimeFenceStale,
    RuntimeStorageUnavailable,
)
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
