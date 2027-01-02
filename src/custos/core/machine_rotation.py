"""Journal a replacement before the old machine principal can be revoked."""

from __future__ import annotations

import base64
import os
import secrets
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from custos.core.machine_credential_vault import (
    MachineCredential,
    MachineCredentialError,
    MachineCredentialHttpClient,
    MachineCredentialRejectedError,
    MachineCredentialTransportError,
    MachineCredentialVault,
    _fsync_directory,
    _timestamp_text,
    canonical_rotation_proof,
    generate_machine_identity,
    resolve_age_recipient,
)
from custos.core.runner_toml import RunnerToml, require_attested


@contextmanager
def identity_lock(path: Path, *, exclusive: bool) -> Iterator[None]:
    """Keep the current runner identity stable while the daemon is using it."""
    import fcntl

    path = path.expanduser().resolve()
    with path.open("rb") as handle:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(handle, mode | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise MachineCredentialError("machine identity is busy") from exc
        if not os.path.samestat(os.fstat(handle.fileno()), path.stat()):
            raise MachineCredentialError("machine identity changed during startup")
        yield


def journal_for(record: RunnerToml) -> MachineCredentialVault:
    vault = Path(record.machine_vault_path).expanduser().resolve()
    return MachineCredentialVault(vault.with_name(vault.name + ".rotation"))


def _prepare(
    journal: MachineCredentialVault, previous: RunnerToml, recipient: str, reason: str
) -> None:
    private, key_id = generate_machine_identity()
    credential_id = uuid4()
    with tempfile.TemporaryDirectory(dir=journal.path.parent) as directory:
        prepared = MachineCredentialVault(Path(directory) / "proposal.enc")
        prepared._persist_document(
            {
                "previous": asdict(previous),
                "reason": reason,
                "recipient": recipient,
                "credential_id": str(credential_id),
                "key_id": key_id,
                "private": base64.b64encode(private.private_bytes_raw()).decode("ascii"),
                "secret": secrets.token_hex(32),
            },
            age_recipient=recipient,
        )
        # A mistyped recipient must not strand a still usable principal.
        prepared._load_document()
        os.replace(prepared.path, journal.path)
        _fsync_directory(journal.path.parent)


def _request(
    previous: RunnerToml, old: MachineCredential, new: MachineCredential, reason: str
) -> None:
    old.assert_binding(previous)
    challenge = uuid4()
    correlation = uuid4()
    proof = canonical_rotation_proof(
        credential=old,
        challenge_nonce=challenge,
        correlation_id=correlation,
        new_machine_key_id=new.machine_key_id,
        new_public_key=new.public_key_bytes,
        reason=reason,
    )
    body = {
        "tenant_id": old.tenant_id,
        "runner_id": str(old.runner_id),
        "credential_id": str(old.credential_id),
        "credential_version": old.credential_version,
        "challenge_nonce": str(challenge),
        "correlation_id": str(correlation),
        "new_machine_key_id": new.machine_key_id,
        "new_public_key_base64": base64.b64encode(new.public_key_bytes).decode("ascii"),
        "new_long_term_credential": new.machine_credential,
        "proof_signature_base64": old.sign(proof),
        "reason": reason,
    }
    try:
        # Only the subsequent signed readback can activate a local identity.
        MachineCredentialHttpClient(previous.backend_url, old).post(
            "/api/v1/runner-credentials/rotate", body, correlation_id=correlation
        )
    except (MachineCredentialTransportError, OSError):
        pass


def rotate(
    path: Path, *, reason: str | None = None, recipient: str | None = None
) -> MachineCredential:
    """A retry reuses the encrypted proposal. Without a reason only reconcile, never issue."""
    with identity_lock(path, exclusive=True):
        metadata = require_attested(RunnerToml.read(path), action="rotate machine identity")
        vault = MachineCredentialVault(Path(metadata.machine_vault_path))
        journal = journal_for(metadata)
        pending = journal.path.exists()
        if not pending:
            if reason is None:
                raise MachineCredentialError("no pending rotation")
            old = vault.load()
            old.assert_binding(metadata)
            _prepare(journal, metadata, resolve_age_recipient(recipient), reason)
        # Prove that the staged ciphertext can be opened before contacting the owner.
        doc = journal._load_document()
        try:
            previous = RunnerToml(**doc["previous"])
            new_id = UUID(doc["credential_id"])
            raw = f"rkc1.{previous.tenant_id}.{previous.runner_id}.{new_id}.{doc['secret']}"
            # This short local deadline is only for signing verify. No provisional
            # credential or guessed expiry is ever installed in the active vault.
            candidate = MachineCredential(
                tenant_id=previous.tenant_id,
                runner_id=UUID(previous.runner_id),
                credential_id=new_id,
                credential_version=previous.credential_version + 1,
                credential_valid_until=datetime.now(UTC) + timedelta(minutes=3),
                machine_key_id=doc["key_id"],
                machine_credential=raw,
                private_key_bytes=base64.b64decode(doc["private"], validate=True),
            )
            target = doc["recipient"]
            saved_reason = doc["reason"]
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise MachineCredentialError("invalid encrypted rotation journal") from exc
        current = MachineCredential.from_document(vault._load_document())
        updated = replace(
            previous,
            credential_id=str(new_id),
            credential_version=candidate.credential_version,
            machine_key_id=candidate.machine_key_id,
            credential_valid_until=_timestamp_text(current.credential_valid_until),
        )
        installed = current == replace(
            candidate, credential_valid_until=current.credential_valid_until
        )
        if metadata != previous and not (installed and metadata == updated):
            raise MachineCredentialError("rotation does not belong to this machine identity")
        if not installed and current.credential_id != UUID(previous.credential_id):
            raise MachineCredentialError("active credential changed during rotation")
        client = MachineCredentialHttpClient(previous.backend_url, candidate)
        if pending:
            try:
                expiry = client.verified_expiry()
            except MachineCredentialRejectedError:
                if installed:
                    raise
                current.assert_binding(previous)
                MachineCredentialHttpClient(previous.backend_url, current).verify_active()
                if reason is None:
                    # Only a direct retry may reissue a request that never arrived.
                    return current
                _request(previous, current, candidate, saved_reason)
                expiry = client.verified_expiry()
        else:
            _request(previous, current, candidate, saved_reason)
            expiry = client.verified_expiry()
        new = replace(candidate, credential_valid_until=expiry)
        updated = replace(updated, credential_valid_until=_timestamp_text(expiry))
        if not installed:
            vault.persist(new, age_recipient=target)
        vault.load().assert_binding(updated)
        if metadata != updated:
            RunnerToml.write(path, updated)
        _fsync_directory(path.expanduser().resolve().parent)
        new.assert_binding(RunnerToml.read(path))
        journal.invalidate()
        return new
