"""Issue an offline local permit under the configured management identity."""

from __future__ import annotations

import os
import stat
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from custos.core.runtime_handoff import RuntimeHandoffRequest
from custos.local.authorization import LocalRunPermitV1, local_operator_key_id, sign_local_permit
from custos.local.handoff_authorization import sign_handoff_request
from custos.local.manifest import parse_canonical_document, parse_local_manifest
from custos.local.production_identity import (
    PRODUCTION_POLICY,
    ProductionIdentity,
    read_system_file,
    system_path,
)

_MAX_KEY_BYTES = 4096


def _require_isolated_interpreter() -> None:
    if not sys.flags.isolated or not sys.dont_write_bytecode:
        raise ValueError("management signing requires an isolated operator interpreter")


def _read_policy() -> ProductionIdentity:
    return parse_canonical_document(read_system_file(PRODUCTION_POLICY), ProductionIdentity)


def _read_operator_key(path: Path, uid: int) -> Ed25519PrivateKey:
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("management key path must be canonical")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != uid
            or before.st_nlink != 1
            or before.st_mode & 0o077
            or not 0 < before.st_size <= _MAX_KEY_BYTES
        ):
            raise ValueError("management key must be a private operator-owned regular file")
        raw = stream.read(_MAX_KEY_BYTES + 1)
        after = os.fstat(stream.fileno())
    if len(raw) != before.st_size or (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
        after.st_size,
        after.st_mtime_ns,
        after.st_ctime_ns,
    ):
        raise ValueError("management key changed during read")
    try:
        key = load_pem_private_key(raw, password=None)
    except (TypeError, ValueError, UnsupportedAlgorithm):
        raise ValueError("management key could not be loaded") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("management signing requires an Ed25519 private key")
    return key


def _operator_signing_policy() -> ProductionIdentity:
    _require_isolated_interpreter()
    profile = _read_policy()
    uid = os.getuid()
    if uid <= 0 or uid != os.geteuid() or uid != profile.operator_uid or uid == profile.service_uid:
        raise ValueError("management signing requires the actual distinct operator UID")
    system_path(Path(sys.prefix).resolve(strict=True), directory=True)
    system_path(Path(sys.executable).resolve(strict=True))
    return profile


def issue_operator_permit(
    *,
    run_manifest: Path,
    authorization_epoch: int,
    not_before_utc: str | None,
    expires_at_utc: str,
    exit_until_utc: str,
) -> bytes:
    """Bind the selected manifest and explicit UTC interval without acquiring a lease."""
    profile = _operator_signing_policy()
    manifest = parse_local_manifest(read_system_file(run_manifest))
    public = Ed25519PublicKey.from_public_bytes(bytes.fromhex(profile.operator_public_key))
    issued = datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    permit = LocalRunPermitV1(
        schema_version=1,
        permit_id=uuid4(),
        run_id=manifest.run_id,
        manifest_digest=manifest.digest,
        account_scope=manifest.account_identity.scope_digest,
        control_registry_id=profile.control_registry_id,
        authorization_epoch=authorization_epoch,
        operator_id=profile.operator_id,
        key_id=local_operator_key_id(public),
        issued_at_utc=issued,
        not_before_utc=issued if not_before_utc is None else not_before_utc,
        expires_at_utc=expires_at_utc,
        exit_until_utc=exit_until_utc,
    )
    return sign_local_permit(
        permit, _read_operator_key(profile.management_private_key, profile.operator_uid)
    )


def issue_operator_handoff(
    *,
    run_manifest: Path,
    authorization_epoch: int,
    transfer_id: UUID,
    target_run_id: UUID,
    target_descriptor_sha256: str,
) -> bytes:
    """Issue a local-to-platform drain request as the independent operator."""
    profile = _operator_signing_policy()
    manifest = parse_local_manifest(read_system_file(run_manifest))
    request = RuntimeHandoffRequest(
        transfer_id=transfer_id,
        control_registry_id=profile.control_registry_id,
        account_scope=manifest.account_identity.scope_digest,
        source_run_id=manifest.run_id,
        source_control="local",
        source_epoch=authorization_epoch,
        target_run_id=target_run_id,
        target_control="platform",
        target_descriptor_sha256=target_descriptor_sha256,
    )
    key = _read_operator_key(profile.management_private_key, profile.operator_uid)
    if key.public_key().public_bytes_raw().hex() != profile.operator_public_key:
        raise ValueError("management signing key differs from handoff authority")
    return sign_handoff_request(request, operator_id=profile.operator_id, key=key)
