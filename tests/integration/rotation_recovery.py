"""Run from the paired Crucible test with an ephemeral loopback identity on stdin."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from custos.core.machine_credential_vault import (
    MachineCredential,
    MachineCredentialHttpClient,
    MachineCredentialVault,
    _timestamp_text,
)
from custos.core.machine_rotation import journal_for, rotate
from custos.core.runner_toml import RunnerToml


def interrupt(path: Path) -> None:
    post = MachineCredentialHttpClient.post

    def stop_after_commit(self, endpoint, *args, **kwargs):
        response = post(self, endpoint, *args, **kwargs)
        if endpoint.endswith("/rotate") and response["credential_version"] == 2:
            os._exit(77)
        return response

    MachineCredentialHttpClient.post = stop_after_commit
    rotate(path, reason="isolated recovery test")


def exercise(root: Path) -> None:
    fixture = json.load(sys.stdin)
    backend = fixture["backend_url"]
    assert urlsplit(backend).hostname == "127.0.0.1" and fixture["paper_only"] is True
    os.environ["HOME"] = str(root)
    key = root / "test.age"
    os.environ["SOPS_AGE_KEY_FILE"] = str(key)
    subprocess.run(["age-keygen", "-o", key], capture_output=True, check=True)
    recipient = subprocess.check_output(["age-keygen", "-y", key], text=True).strip()
    os.environ["SOPS_AGE_RECIPIENT"] = recipient
    initial = MachineCredential.from_document(
        {
            "schema_version": 1,
            **{
                name: fixture[name]
                for name in (
                    "tenant_id",
                    "runner_id",
                    "credential_id",
                    "credential_version",
                    "credential_valid_until",
                    "machine_key_id",
                    "machine_credential",
                    "private_key_base64",
                    "state",
                )
            },
        }
    )
    vault = MachineCredentialVault(root / "machine.enc")
    vault.persist(initial, age_recipient=recipient)
    path = root / "runner.toml"
    metadata = RunnerToml(
        tenant_id=initial.tenant_id,
        runner_id=str(initial.runner_id),
        backend_url=backend,
        credential_id=str(initial.credential_id),
        credential_version=initial.credential_version,
        credential_valid_until=_timestamp_text(initial.credential_valid_until),
        machine_key_id=initial.machine_key_id,
        machine_vault_path=str(vault.path),
        enrolled_at="2026-01-01T00:00:00Z",
    )
    RunnerToml.write(path, metadata)
    MachineCredentialHttpClient(backend, initial).verify_active()
    child = subprocess.run([sys.executable, "-B", __file__, str(path)], check=False)
    assert child.returncode == 77 and journal_for(metadata).path.exists()
    assert vault.load() == initial and RunnerToml.read(path) == metadata
    recovered = rotate(path)
    assert recovered.credential_version == 2 and recovered == vault.load()
    recovered.assert_binding(RunnerToml.read(path))
    MachineCredentialHttpClient(backend, recovered).verify_active()
    assert not journal_for(metadata).path.exists()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        interrupt(Path(sys.argv[1]))
    else:
        with TemporaryDirectory() as directory:
            exercise(Path(directory))
