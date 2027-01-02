"""The owner may commit while the runner cannot receive or save its reply."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from custos.cli.subcommands import main
from custos.core.machine_credential_vault import (
    MachineCredential,
    MachineCredentialError,
    MachineCredentialHttpClient,
    MachineCredentialRejectedError,
    MachineCredentialTransportError,
    MachineCredentialVault,
    _timestamp_text,
    generate_machine_identity,
)
from custos.core.machine_rotation import identity_lock, journal_for, rotate
from custos.core.runner_toml import RunnerToml


@pytest.fixture
def setup_identity(tmp_path, monkeypatch):
    if not shutil.which("age-keygen") or not shutil.which("sops"):
        pytest.skip("requires local sops and age-keygen")
    key = tmp_path / "age"
    subprocess.run(["age-keygen", "-o", key], check=True, capture_output=True)
    recipient = subprocess.check_output(["age-keygen", "-y", key], text=True).strip()
    monkeypatch.setenv("SOPS_AGE_KEY_FILE", str(key))
    monkeypatch.setenv("SOPS_AGE_RECIPIENT", recipient)
    private, key_id = generate_machine_identity()
    old = MachineCredential(
        "acme",
        uuid4(),
        uuid4(),
        1,
        datetime.now(UTC) + timedelta(hours=1),
        key_id,
        "rkc1.synthetic",
        private.private_bytes_raw(),
    )
    vault = MachineCredentialVault(tmp_path / "vault" / "machine.enc")
    vault.persist(old, age_recipient=recipient)
    record = RunnerToml(
        "acme",
        str(old.runner_id),
        "http://127.0.0.1:1",
        str(old.credential_id),
        1,
        _timestamp_text(old.credential_valid_until),
        key_id,
        str(vault.path),
        "2026-01-01T00:00:00Z",
    )
    path = tmp_path / "runner.toml"
    RunnerToml.write(path, record)
    return path, vault, old, record


def authority(monkeypatch, *, offline=False, interrupted=False):
    requests = []
    expiry = datetime.now(UTC) + timedelta(days=90)

    def post(client, endpoint, body, **kwargs):
        credential = client.credential
        if endpoint.endswith("/rotate"):
            requests.append(body["new_long_term_credential"])
            if interrupted and len(requests) == 1:
                raise SystemExit(42)
            raise MachineCredentialTransportError("lost reply")
        if endpoint.endswith("/revoke"):
            assert credential.credential_version == 2
            return {"state": "revoked"}
        assert endpoint.endswith("/verify")
        if offline and len(requests) == 1 and credential.credential_version == 2:
            raise MachineCredentialRejectedError("unknown credential")
        if credential.credential_version == 2:
            assert credential.machine_credential == requests[-1]
        return {
            **body,
            "state": "active",
            "machine_key_id": credential.machine_key_id,
            "credential_valid_until": _timestamp_text(
                expiry if credential.credential_version == 2 else credential.credential_valid_until
            ),
        }

    monkeypatch.setattr(MachineCredentialHttpClient, "post", post)
    return requests


def test_committed_reply_lost(setup_identity, monkeypatch, capsys):
    path, vault, old, record = setup_identity
    requests = authority(monkeypatch)
    assert (
        main(["credential", "rotate", "--runner-toml", str(path), "--reason", "maintenance"]) == 0
    )
    assert len(requests) == 1 and vault.load().credential_version == 2
    vault.load().assert_binding(RunnerToml.read(path))
    assert not journal_for(record).path.exists()
    captured = capsys.readouterr()
    for secret in [requests[0], old.machine_credential]:
        assert secret not in captured.out + captured.err + path.read_text() + vault.path.read_text()


def test_unsent_reuses_encrypted_proposal_and_alerts_on_start(setup_identity, monkeypatch, capsys):
    path, vault, old, record = setup_identity
    requests = authority(monkeypatch, offline=True)
    with pytest.raises(MachineCredentialRejectedError):
        rotate(path, reason="maintenance")
    journal = journal_for(record)
    assert requests[0] not in journal.path.read_text()
    assert journal.path.stat().st_mode & 0o077 == 0
    assert (
        main(
            [
                "start",
                "--runner-toml",
                str(path),
                "--ready-file",
                str(path.parent / "ready"),
                "--enabled-mode",
                "sandbox",
            ]
        )
        == 1
    )
    assert "machine_credential_rotation_unfinished" in capsys.readouterr().err
    assert len(requests) == 1 and vault.load() == old
    assert rotate(path, reason="retry").credential_version == 2
    assert len(requests) == 2 and requests[0] == requests[1]


@pytest.mark.parametrize("failure", ["before_metadata", "before_cleanup"])
def test_interrupted_local_writes(setup_identity, monkeypatch, failure):
    path, vault, _, record = setup_identity
    requests = authority(monkeypatch)

    def fail(*args):
        raise OSError("simulated write interruption")

    with monkeypatch.context() as patch:
        if failure == "before_metadata":
            patch.setattr(RunnerToml, "write", fail)
        else:
            patch.setattr(MachineCredentialVault, "invalidate", fail)
        with pytest.raises(OSError):
            rotate(path, reason="maintenance")
    assert journal_for(record).path.exists()
    assert rotate(path) == vault.load()
    vault.load().assert_binding(RunnerToml.read(path))
    assert len(requests) == 1 and not journal_for(record).path.exists()


def test_running_daemon_keeps_identity_and_no_cross_backend_replay(setup_identity, monkeypatch):
    path, vault, old, record = setup_identity
    requests = authority(monkeypatch, interrupted=True)
    with identity_lock(path, exclusive=False), pytest.raises(MachineCredentialError, match="busy"):
        rotate(path, reason="maintenance")
    assert not requests
    with pytest.raises(SystemExit):
        rotate(path, reason="maintenance")
    RunnerToml.write(path, replace(record, backend_url="http://127.0.0.1:2"))
    with pytest.raises(MachineCredentialError, match="does not belong"):
        rotate(path)
    assert len(requests) == 1 and vault.load() == old


def test_revoke_can_resolve_a_lost_response(setup_identity, monkeypatch):
    path, vault, _, record = setup_identity
    requests = authority(monkeypatch, interrupted=True)
    with pytest.raises(SystemExit):
        rotate(path, reason="maintenance")
    assert (
        main(
            [
                "credential",
                "revoke",
                "--runner-toml",
                str(path),
                "--reason",
                "retired",
                "--authority-path",
                str(path.parent / "capability"),
                "--ready-file",
                str(path.parent / "ready"),
            ]
        )
        == 0
    )
    assert len(requests) == 1 and not vault.path.exists() and not journal_for(record).path.exists()


def test_restart_reconciles_committed_rotation_before_daemon(setup_identity, monkeypatch):
    path, vault, _, record = setup_identity
    requests = authority(monkeypatch, interrupted=True)
    with pytest.raises(SystemExit):
        rotate(path, reason="maintenance")
    started = []

    async def run_daemon(*args, **kwargs):
        started.append(vault.load().credential_version)
        with pytest.raises(MachineCredentialError, match="busy"):
            rotate(path, reason="busy")
        return 0

    monkeypatch.setattr("custos.cli._daemon.run_daemon", run_daemon)
    assert (
        main(
            [
                "start",
                "--runner-toml",
                str(path),
                "--ready-file",
                str(path.parent / "ready"),
                "--enabled-mode",
                "sandbox",
            ]
        )
        == 0
    )
    assert len(requests) == 1 and started == [2] and not journal_for(record).path.exists()


def test_wrong_recipient_leaves_active_credential_and_no_journal(setup_identity, monkeypatch):
    path, vault, old, record = setup_identity
    requests = authority(monkeypatch)
    other = path.parent / "other.age"
    subprocess.run(["age-keygen", "-o", other], capture_output=True, check=True)
    recipient = subprocess.check_output(["age-keygen", "-y", other], text=True).strip()
    with pytest.raises(MachineCredentialError, match="decrypt"):
        rotate(path, reason="test", recipient=recipient)
    assert not requests and not journal_for(record).path.exists() and vault.load() == old


@pytest.mark.parametrize(
    "bad",
    [
        {"state": "revoked"},
        {"credential_valid_until": "2020-01-01T00:00:00Z"},
        {"machine_key_id": "unexpected"},
    ],
)
def test_invalid_readback_never_activates_new_key(setup_identity, monkeypatch, bad):
    path, vault, old, record = setup_identity
    requests = authority(monkeypatch)
    post = MachineCredentialHttpClient.post

    def altered(*args, **kwargs):
        return {**post(*args, **kwargs), **bad}

    monkeypatch.setattr(MachineCredentialHttpClient, "post", altered)
    with pytest.raises(MachineCredentialError):
        rotate(path, reason="maintenance")
    assert len(requests) == 1 and vault.load() == old and journal_for(record).path.exists()
