"""Exercise the onboarding state transitions with no broker or authority service."""

from __future__ import annotations

import argparse
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest

from custos.cli.subcommands import nats_transport as cli
from custos.cli.subcommands import publish_capability
from tests.test_initial_capability import initial
from tests.test_onboarding_readback import local_state as local_state
from tests.test_publish_capability import RUNNER_ID, TENANT_ID
from tests.test_publish_capability import publication as publication


@pytest.fixture
def transport(local_state, monkeypatch, capsys):
    state = local_state
    state.publication.receipt_path.unlink()
    assert publish_capability.run(initial(state.publication)) == 0
    capsys.readouterr()
    state.intent = uuid4()
    state.active.credential_generation = 1
    state.active.require_opening_release_channel = Mock()
    state.operation = SimpleNamespace(
        tenant_id=TENANT_ID,
        runner_id=UUID(RUNNER_ID),
        trading_mode="testnet",
        operation_kind="issue",
        expected_active_generation=None,
        operation_id=uuid4(),
        target_generation=1,
        user_public_key="fixture-public-id",
        user_seed=object(),
        authorization_intent_id=state.intent,
        expected_issuer_public_key="fixture-issuer",
    )
    state.active.operation_id = state.operation.operation_id
    state.active.user_public_key = state.operation.user_public_key
    state.active.user_seed = state.operation.user_seed
    state.pending = cli.RunnerNatsTransportBundle(active=None, pending_operation=state.operation)
    state.vault = Mock()
    state.vault.path = state.args.transport_vault_dir / "testnet.enc"
    state.vault.path.parent.mkdir(parents=True)
    state.vault.load.return_value = state.pending
    state.client = Mock()
    state.client.prepare_initial.return_value = state.operation
    state.client.execute.return_value = SimpleNamespace(
        operation_id=state.operation.operation_id, credential=state.active
    )
    state.connect = AsyncMock()
    monkeypatch.setattr(cli, "_connect", state.connect)
    monkeypatch.setattr(cli, "_close", AsyncMock())
    monkeypatch.setattr(cli, "RunnerNatsTransportVault", lambda *a: state.vault)
    monkeypatch.setattr(cli, "RunnerNatsTransportAuthorityClient", Mock(return_value=state.client))
    parser = argparse.ArgumentParser()
    cli.register(parser.add_subparsers(dest="command"))
    state.args = parser.parse_args(
        [
            "nats-transport",
            "enroll",
            "--initial-onboarding",
            TENANT_ID,
            RUNNER_ID,
            "--authorization-intent-id",
            str(state.intent),
            "--trading-mode",
            "testnet",
            "--crucible-url",
            state.runner.backend_url,
            "--nats-url",
            "tls://runner.example.test:4222",
            "--nats-server-name",
            "runner.example.test",
            "--runner-toml",
            str(state.args.runner_toml),
            "--transport-vault-dir",
            str(state.args.transport_vault_dir),
            "--age-recipient",
            "age1fixture",
            "--issuer-public-key",
            "fixture-issuer",
        ]
    )
    return state


def assert_result(capsys, expected):
    output = capsys.readouterr()
    assert output.err == ""
    assert json.loads(output.out) == {
        "state": expected,
        "tenant_id": TENANT_ID,
        "runner_id": RUNNER_ID,
        "enabled_mode": "testnet",
        "capability_version": 1,
        "nats_credential_generation": 1,
    }


def test_first_issue_is_persisted_before_submission(transport, capsys):
    state = transport

    def execute(operation, **kwargs):
        state.vault.persist.assert_called_once()
        assert state.vault.persist.call_args.args[0].pending_operation is operation
        assert operation.authorization_intent_id == state.intent
        return SimpleNamespace(operation_id=operation.operation_id, credential=state.active)

    state.client.execute.side_effect = execute
    assert cli.run(state.args) == 0
    assert_result(capsys, "issued")
    state.client.prepare_initial.assert_called_once()
    state.connect.assert_awaited_once()
    assert state.active.require_opening_release_channel.called
    assert state.vault.persist.call_count == 2
    assert state.vault.persist.call_args.args[0].active is state.active


def test_interrupted_issue_resumes_same_operation_without_second_prepare(transport, capsys):
    state = transport
    state.vault.path.touch()
    assert cli.run(state.args) == 0
    assert_result(capsys, "resumed")
    state.client.prepare_initial.assert_not_called()
    state.vault.persist.assert_called_once()
    assert state.vault.persist.call_args.args[0].active is state.active
    assert state.client.execute.call_args.args[0] is state.operation
    state.connect.assert_awaited_once()


def test_retry_after_interrupted_submission_reuses_the_saved_operation(transport, capsys):
    state = transport

    def persist(bundle, **kwargs):
        state.vault.path.touch()
        state.vault.load.return_value = bundle

    state.vault.persist.side_effect = persist
    state.client.execute.side_effect = [
        cli.RunnerNatsTransportError("fixture detail"),
        SimpleNamespace(operation_id=state.operation.operation_id, credential=state.active),
    ]
    assert cli.run(state.args) == 1
    error = capsys.readouterr()
    assert not error.out and "fixture detail" not in error.err
    assert cli.run(state.args) == 0
    assert_result(capsys, "resumed")
    state.client.prepare_initial.assert_called_once()
    assert state.vault.persist.call_count == 2
    assert state.vault.load.return_value.active is state.active
    first, second = state.client.execute.call_args_list
    assert first.args[0] is second.args[0] is state.operation
    state.connect.assert_awaited_once()


@pytest.mark.parametrize("incompatible", ["channel", "generation", "identity"])
def test_incompatible_completion_keeps_the_original_pending_issue(transport, capsys, incompatible):
    state = transport
    if incompatible == "channel":
        state.active.require_opening_release_channel.side_effect = cli.RunnerNatsTransportError(
            "missing channel"
        )
    elif incompatible == "generation":
        state.active.credential_generation = 2
    else:
        state.active.runner_id = uuid4()
    assert cli.run(state.args) == 1
    assert not capsys.readouterr().out
    state.vault.persist.assert_called_once()
    assert state.vault.persist.call_args.args[0].pending_operation is state.operation
    state.connect.assert_not_awaited()


@pytest.mark.parametrize("change", ["version", "bindings", "channel"])
def test_capability_preconditions_precede_initial_issue(transport, capsys, monkeypatch, change):
    from dataclasses import replace

    state = transport
    receipt = cli.RunnerCapabilityReceipt.load(state.publication.receipt_path)
    if change == "version":
        receipt = replace(receipt, capability_version=2)
    elif change == "bindings":
        receipt = replace(receipt, scope_bindings=(object(),))
    else:
        receipt = replace(receipt, capability_manifest={})
    monkeypatch.setattr(cli, "_onboarding_receipt", lambda *args: receipt)
    assert cli.run(state.args) == 1
    assert not capsys.readouterr().out
    state.client.prepare_initial.assert_not_called()
    state.vault.persist.assert_not_called()


def test_busy_state_root_cannot_start_a_second_operation(transport, capsys):
    import fcntl
    import os

    state = transport
    root = os.open(state.publication.tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(root, fcntl.LOCK_EX)
        assert cli.run(state.args) == 1
        assert not capsys.readouterr().out
        state.client.prepare_initial.assert_not_called()
        state.client.execute.assert_not_called()
    finally:
        os.close(root)


def test_no_success_output_without_an_active_first_generation(transport, capsys):
    transport.client.execute.return_value.credential = None
    assert cli.run(transport.args) == 1
    assert not capsys.readouterr().out


def test_active_transport_only_reports_local_state(transport, capsys):
    state = transport
    state.vault.path.touch()
    state.vault.load.return_value = state.bundle
    assert cli.run(state.args) == 0
    assert_result(capsys, "existing")
    state.client.execute.assert_not_called()
    state.client.prepare_initial.assert_not_called()
    state.vault.persist.assert_not_called()
    state.connect.assert_not_awaited()
    cli.RunnerNatsTransportAuthorityClient.assert_not_called()


@pytest.mark.parametrize(
    "case",
    [
        "tenant",
        "runner",
        "mode",
        "authority",
        "http",
        "nil",
        "receipt",
        "pending_tenant",
        "pending_runner",
        "pending_mode",
        "pending_intent",
        "pending_issuer",
        "pending_kind",
        "pending_active",
        "already_rotated",
        "invalid_path",
    ],
)
def test_wrong_initial_context_is_not_resumed_or_replaced(transport, capsys, case):
    state = transport
    state.vault.path.touch()
    if case == "tenant":
        state.args.initial_onboarding[0] = "other"
    elif case == "runner":
        state.args.initial_onboarding[1] = str(uuid4())
    elif case == "mode":
        state.args.trading_mode = "live"
    elif case == "authority":
        state.args.crucible_url = "https://different.example.test"
    elif case == "http":
        state.args.crucible_url = state.runner.backend_url = "http://service.example.test"
    elif case == "nil":
        state.args.authorization_intent_id = state.operation.authorization_intent_id = UUID(int=0)
    elif case == "receipt":
        state.publication.receipt_path.unlink()
    elif case == "invalid_path":
        state.args.transport_vault_dir = state.args.runner_toml.parent
    elif case == "pending_tenant":
        state.operation.tenant_id = "other"
    elif case == "pending_runner":
        state.operation.runner_id = uuid4()
    elif case == "pending_mode":
        state.operation.trading_mode = "sandbox"
    elif case == "pending_intent":
        state.operation.authorization_intent_id = uuid4()
    elif case == "pending_issuer":
        state.operation.expected_issuer_public_key = "other"
    elif case == "pending_kind":
        state.operation.operation_kind = "rotate"
    elif case == "pending_active":
        state.vault.load.return_value = SimpleNamespace(
            active=state.active, pending_operation=state.operation
        )
    elif case == "already_rotated":
        state.active.credential_generation = 2
        state.vault.load.return_value = state.bundle
    else:
        pytest.fail(case)
    assert cli.run(state.args) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "Initial transport onboarding unavailable.\n"
    state.client.prepare_initial.assert_not_called()
    state.client.execute.assert_not_called()
    state.vault.persist.assert_not_called()
    state.connect.assert_not_awaited()


@pytest.mark.parametrize("state_name", ["issued", "resumed", "existing"])
def test_live_onboarding_checks_machine_before_issuing_or_resuming(
    transport, monkeypatch, capsys, state_name
):
    state = transport
    state.args.trading_mode = state.operation.trading_mode = state.active.trading_mode = "live"
    state.profile.return_value.trading_mode = "live"
    state.vault.path = state.args.transport_vault_dir / "live.enc"
    if state_name != "issued":
        state.vault.path.touch()
    if state_name == "existing":
        state.vault.load.return_value = state.bundle
    authority = Mock()
    monkeypatch.setattr(cli, "MachineCredentialHttpClient", Mock(return_value=authority))
    authority.verify_active.side_effect = cli.MachineCredentialError("machine unavailable")
    assert cli.run(state.args) == 1
    assert not capsys.readouterr().out
    authority.verify_active.assert_called_once_with(require_live=True)
    state.client.prepare_initial.assert_not_called()
    state.client.execute.assert_not_called()
    state.vault.persist.assert_not_called()
    authority.verify_active.side_effect = None
    assert cli.run(state.args) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["state"] == state_name and answer["enabled_mode"] == "live"
    assert state.client.prepare_initial.call_count == (state_name == "issued")
    assert state.client.execute.call_count == (state_name != "existing")
