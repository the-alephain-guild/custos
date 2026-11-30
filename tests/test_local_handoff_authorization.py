"""Operator-owned drain requests reach the held lease only after verification."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tests.test_local_permit_issuer import issuance as issuance
from tests.test_local_runtime_state import stores
from tests.test_runtime_authority import account
from tests.test_runtime_handoff import running as running


@pytest.mark.parametrize("fault", ["wrong_key", "old_epoch", "another_account"])
def test_invalid_mailbox_request_never_freezes_or_records(running, monkeypatch, tmp_path, fault):
    from custos.local import handoff_authorization as authority

    registry, lease, request, _ = running
    key = Ed25519PrivateKey.generate()
    profile = SimpleNamespace(
        operator_id="fixture", operator_public_key=key.public_key().public_bytes_raw().hex()
    )
    if fault == "wrong_key":
        key = Ed25519PrivateKey.generate()
    elif fault == "old_epoch":
        request = replace(request, source_epoch=2)
    else:
        request = replace(request, account_scope="a" * 64)
    mailbox = tmp_path / "handoff-drain.json"
    mailbox.write_bytes(authority.sign_handoff_request(request, operator_id="fixture", key=key))
    monkeypatch.setattr(authority, "HANDOFF_REQUEST_FILE", mailbox)
    monkeypatch.setattr(authority, "read_system_file", lambda path, **_: path.read_bytes())
    poll = authority.LocalHandoffIngress(
        profile, lease, freeze=lambda: pytest.fail("untrusted request froze Native")
    )
    assert poll() is False and poll() is False
    assert registry.read_handoff(account()) is None
    lease.assert_increase_allowed()


def test_mailbox_validates_once_then_retains_the_durable_result(running, monkeypatch, tmp_path):
    from custos.local import handoff_authorization as authority

    registry, lease, request, _ = running
    key = Ed25519PrivateKey.generate()
    profile = SimpleNamespace(
        operator_id="fixture", operator_public_key=key.public_key().public_bytes_raw().hex()
    )
    path = tmp_path / "handoff-drain.json"
    monkeypatch.setattr(authority, "HANDOFF_REQUEST_FILE", path)
    monkeypatch.setattr(authority, "read_system_file", lambda path, **_: path.read_bytes())
    frozen = []
    poll = authority.LocalHandoffIngress(profile, lease, freeze=lambda: frozen.append(True))
    assert poll() is False
    payload = authority.sign_handoff_request(request, operator_id="fixture", key=key)
    path.write_bytes(payload + b"\n")
    assert poll() is False
    path.write_bytes(payload)
    assert poll() is True
    path.unlink()
    assert poll() is True
    assert frozen == [True]
    assert registry.read_handoff(account()) == request


def test_signed_transfer_id_conflict_leaves_the_other_source_available(
    running, monkeypatch, tmp_path
):
    from custos.local import handoff_authorization as authority

    registry, lease, request, arguments = running
    lease.begin_handoff_drain(request, freeze=lambda: None)
    other = replace(account(), wallet_address="0x" + "3" * 40)
    run_id = uuid4()
    key = Ed25519PrivateKey.generate()
    profile = SimpleNamespace(
        operator_id="fixture",
        operator_public_key=key.public_key().public_bytes_raw().hex(),
    )
    mailbox = tmp_path / "handoff-drain.json"
    monkeypatch.setattr(authority, "HANDOFF_REQUEST_FILE", mailbox)
    monkeypatch.setattr(authority, "read_system_file", lambda path, **_: path.read_bytes())
    conflicting = replace(request, account_scope=other.scope_digest, source_run_id=run_id)
    mailbox.write_bytes(authority.sign_handoff_request(conflicting, operator_id="fixture", key=key))
    with registry.claim(
        other, **(arguments | {"run_id": run_id, "stores": stores(tmp_path / "other")})
    ) as other_lease:
        poll = authority.LocalHandoffIngress(
            profile, other_lease, freeze=lambda: pytest.fail("conflicting request froze Native")
        )
        assert poll() is False
        other_lease.assert_increase_allowed()


def test_authorize_handoff_cli_binds_immutable_request_and_operator(issuance, capsysbinary):
    from custos.cli.subcommands import main
    from custos.local.handoff_authorization import verify_handoff_request

    transfer, target = uuid4(), uuid4()
    assert (
        main(
            [
                "local",
                "authorize-handoff",
                "--run-manifest",
                str(issuance.run_path),
                "--authorization-epoch",
                "1",
                "--transfer-id",
                str(transfer),
                "--target-run-id",
                str(target),
                "--target-descriptor-sha256",
                "b" * 64,
            ]
        )
        == 0
    )
    output = capsysbinary.readouterr()
    assert not output.err
    request = verify_handoff_request(output.out, issuance.profile)
    assert request.source_run_id == issuance.manifest.run_id
    assert request.account_scope == issuance.manifest.account_identity.scope_digest
    assert request.control_registry_id == issuance.profile.control_registry_id
    assert request.transfer_id == transfer and request.target_run_id == target
    assert request.source_control == "local" and request.target_control == "platform"
