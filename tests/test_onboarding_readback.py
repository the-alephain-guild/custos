"""Local onboarding reports exactly the five public values or nothing."""

from __future__ import annotations

import argparse
import base64
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import pytest

from custos.cli.subcommands import nats_transport as cli
from custos.core.machine_credential_vault import MachineCredentialError
from custos.core.runtime_identity import RUNTIME_IMAGE_DIGEST_ENV
from tests.test_publish_capability import (
    IMAGE_DIGEST,
    ROOT,
    RUNNER_ID,
    TENANT_ID,
    Publication,
)
from tests.test_publish_capability import publication as publication


@pytest.fixture
def local_state(publication: Publication, monkeypatch, capsys):
    root = publication.tmp_path
    monkeypatch.setenv(RUNTIME_IMAGE_DIGEST_ENV, IMAGE_DIGEST)
    assert publication.run(publication.template()) == 0
    capsys.readouterr()
    [posted] = publication.posted
    runner = SimpleNamespace(
        tenant_id=TENANT_ID,
        runner_id=RUNNER_ID,
        backend_url="https://authority.example.test",
        machine_vault_path=str(root / "vault" / "runner-machine.enc"),
    )
    machine = SimpleNamespace(
        machine_key_id=posted["key_id"],
        public_key_bytes=base64.b64decode(posted["public_key_base64"]),
        assert_binding=Mock(),
    )
    active = SimpleNamespace(
        tenant_id=TENANT_ID,
        runner_id=UUID(RUNNER_ID),
        trading_mode="testnet",
        issuer_public_key="fixture-issuer",
        credential_generation=3,
    )
    bundle = SimpleNamespace(active=active, pending_operation=None)
    monkeypatch.setattr(cli, "RunnerToml", SimpleNamespace(read=lambda path: runner))
    monkeypatch.setattr(
        cli, "MachineCredentialVault", lambda path: SimpleNamespace(load=lambda: machine)
    )
    monkeypatch.setattr(
        cli, "RunnerNatsTransportVault", lambda path, mode: SimpleNamespace(load=lambda: bundle)
    )
    profile = Mock()
    profile.return_value = Mock(spec=cli.RunnerNatsTransportConnectionProfile)
    profile.return_value.credential = active
    profile.return_value.tenant_id = active.tenant_id
    profile.return_value.runner_id = active.runner_id
    profile.return_value.trading_mode = active.trading_mode
    monkeypatch.setattr(cli, "RunnerNatsTransportConnectionProfile", profile)
    monkeypatch.setattr(
        cli, "RunnerNatsTransportAuthorityClient", Mock(side_effect=AssertionError("offline only"))
    )
    parser = argparse.ArgumentParser()
    cli.register(parser.add_subparsers(dest="command"))
    args = parser.parse_args(
        [
            "nats-transport",
            "verify",
            "--runner-toml",
            str(root / "runner.toml"),
            "--transport-vault-dir",
            str(root / "vault" / "runner-nats-transport"),
            "--trading-mode",
            "testnet",
            "--nats-url",
            "tls://runner.example.test:4222",
            "--nats-server-name",
            "runner.example.test",
            "--issuer-public-key",
            "fixture-issuer",
            "--onboarding-readback",
        ]
    )
    return SimpleNamespace(
        args=args,
        runner=runner,
        machine=machine,
        active=active,
        bundle=bundle,
        publication=publication,
        profile=profile,
    )


def test_readback_uses_the_actual_publication_receipt(local_state, capsys):
    state = local_state
    before = state.publication.receipt_path.read_bytes()
    assert cli.run(state.args) == 0
    output = capsys.readouterr()
    assert not output.err
    assert len(output.out.splitlines()) == 1
    assert json.loads(output.out) == {
        "tenant_id": TENANT_ID,
        "runner_id": RUNNER_ID,
        "enabled_mode": "testnet",
        "capability_version": 1,
        "nats_credential_generation": 3,
    }
    assert state.publication.receipt_path.read_bytes() == before
    state.profile.assert_called_once()
    state.machine.assert_binding.assert_called_once_with(state.runner)


@pytest.mark.parametrize("advertised, supported", [(True, False), (True, True), (False, False)])
def test_readback_checks_the_same_opening_channel_as_start(
    local_state, capsys, advertised, supported
):
    state = local_state
    if advertised:
        golden = ROOT / "docs/authority/runner-fact-opening-release-golden-v1.json"
        manifest = json.loads(golden.read_text())["capability_manifest"]
        manifest.pop("runtime")
        for field in tuple(manifest):
            if field.endswith("_scope_bindings"):
                del manifest[field]
        assert state.publication.run(manifest) == 0
        capsys.readouterr()
    check = Mock()
    if not supported:
        check.side_effect = cli.RunnerNatsTransportError("opening release channel missing")
    state.active.require_opening_release_channel = check
    code = cli.run(state.args)
    output = capsys.readouterr()
    if advertised and not supported:
        assert code == 1
        assert not output.out
    else:
        assert code == 0
        assert json.loads(output.out)["capability_version"] == (2 if advertised else 1)
    assert check.call_count == int(advertised)


def test_plain_verify_keeps_its_original_output(local_state, capsys):
    state = local_state
    state.args.onboarding_readback = False
    state.publication.receipt_path.unlink()
    assert cli.run(state.args) == 0
    assert capsys.readouterr().out == (
        f"NATS transport verified: tenant_id={TENANT_ID} runner_id={RUNNER_ID} "
        "trading_mode=testnet generation=3\n"
    )


@pytest.mark.parametrize(
    "case",
    [
        "transport_tenant",
        "transport_runner",
        "transport_mode",
        "pending",
        "wrong_mode",
        "runner_tenant",
        "runner_id",
        "machine_binding",
        "machine_key",
        "machine_digest",
        "receipt_absent",
        "receipt_generation",
        "receipt_binding",
        "receipt_malformed",
        "runtime",
        "state_path",
        "machine_path",
        "receipt_link",
        "source_runtime",
    ],
)
def test_inconsistent_local_state_has_no_readback(local_state, monkeypatch, capsys, case):
    state = local_state
    receipt = state.publication.receipt_path
    other = "10000000-0000-4000-8000-000000000002"
    if case == "transport_tenant":
        state.active.tenant_id = "other"
    elif case == "transport_runner":
        state.active.runner_id = UUID(other)
    elif case == "transport_mode":
        state.active.trading_mode = "sandbox"
    elif case == "pending":
        state.bundle.pending_operation = object()
    elif case == "wrong_mode":
        state.args.trading_mode = "live"
        state.active.trading_mode = "live"
    elif case == "runner_tenant":
        state.runner.tenant_id = state.active.tenant_id = "other"
    elif case == "runner_id":
        state.runner.runner_id = other
        state.active.runner_id = UUID(other)
    elif case == "machine_binding":
        state.machine.assert_binding.side_effect = MachineCredentialError("fixture-internal")
    elif case == "machine_key":
        state.machine.machine_key_id = "other"
    elif case == "machine_digest":
        state.machine.public_key_bytes = b"x" * 32
    elif case == "receipt_absent":
        receipt.unlink()
    elif case == "receipt_malformed":
        receipt.write_text("fixture-internal")
    elif case in ("receipt_generation", "receipt_binding"):
        data = json.loads(receipt.read_bytes())
        if case == "receipt_generation":
            data["capability_version"] = True
        else:
            data["binding_status"] = "pending_projection"
        receipt.write_text(json.dumps(data))
    elif case == "runtime":
        monkeypatch.setenv(RUNTIME_IMAGE_DIGEST_ENV, "sha256:" + "c" * 64)
    elif case == "state_path":
        state.args.transport_vault_dir = receipt.parent / "unexpected"
    elif case == "machine_path":
        state.runner.machine_vault_path = str(receipt.parent / "other.enc")
    elif case == "receipt_link":
        target = receipt.with_name("other.json")
        receipt.rename(target)
        receipt.symlink_to(target)
    elif case == "source_runtime":
        monkeypatch.delenv(RUNTIME_IMAGE_DIGEST_ENV)
    else:
        pytest.fail(case)
    assert cli.run(state.args) == 1
    output = capsys.readouterr()
    assert not output.out
    assert output.err == "Runner onboarding readback unavailable.\n"


def test_live_readback_is_local_and_requires_the_same_live_profile(
    local_state, monkeypatch, capsys
):
    state = local_state
    state.args.trading_mode = state.active.trading_mode = (
        state.profile.return_value.trading_mode
    ) = "live"
    monkeypatch.setattr(
        cli, "MachineCredentialHttpClient", Mock(side_effect=AssertionError("unexpected contact"))
    )
    assert cli.run(state.args) == 0
    assert json.loads(capsys.readouterr().out)["enabled_mode"] == "live"
    state.active.trading_mode = "testnet"
    assert cli.run(state.args) == 1
    assert not capsys.readouterr().out
