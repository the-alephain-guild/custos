"""Read an age-backed per-key Papertrade credential without exporting its secret."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from pathlib import Path

from Crypto.Hash import keccak
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from pydantic import SecretStr

from custos.core.log import get_logger
from custos.core.machine_credential_vault import MachineCredential
from custos.core.per_key_vault import sops_json_decrypt_command
from custos.local.manifest import LocalRunManifestV1
from custos.local.production_identity import ProductionIdentity, read_system_file, system_path

_log = get_logger("custos.local_production_vault")
_HANDOFF_MACHINE_VAULT = ".handoff-runner.enc"


def session_address(secret: str) -> str:
    """Derive only the public address, in process, with Ethereum Keccak."""
    if not isinstance(secret, str) or re.fullmatch(r"0x[0-9a-fA-F]{64}", secret) is None:
        raise ValueError("invalid Papertrade session key")
    scalar = int(secret[2:], 16)
    curve = ec.SECP256K1()
    if not 0 < scalar < curve.group_order:
        raise ValueError("invalid Papertrade session key")
    try:
        key = ec.derive_private_key(scalar, curve)
    except ValueError:
        raise ValueError("invalid Papertrade session key") from None
    public = key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    return "0x" + keccak.new(data=public[1:], digest_bits=256).hexdigest()[-40:]


def _private_age_identity(path: Path) -> None:
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("invalid daemon age identity path")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("age identity must be private to the service")


def _age_only_envelope(raw: bytes) -> None:
    parsed = json.loads(raw)
    metadata = parsed.get("sops") if isinstance(parsed, dict) else None
    if not isinstance(metadata, dict) or not metadata.get("age"):
        raise ValueError("local production vault requires a SOPS age envelope")
    if set(metadata) - {
        "age",
        "pgp",
        "kms",
        "gcp_kms",
        "azure_kv",
        "hc_vault",
        "lastmodified",
        "mac",
        "unencrypted_suffix",
        "encrypted_regex",
        "version",
    }:
        raise ValueError("unknown SOPS production vault metadata")
    if any(metadata.get(name) for name in ("pgp", "kms", "gcp_kms", "azure_kv", "hc_vault")):
        raise ValueError("local production vault cannot use network-managed keys")


def _read_vault_entry(profile: ProductionIdentity, filename: str) -> object:
    system_path(profile.vault_directory, directory=True)
    _private_age_identity(profile.age_identity)
    entry = profile.vault_directory / filename
    encrypted = read_system_file(entry)
    _age_only_envelope(encrypted)
    arguments = sops_json_decrypt_command(Path("/dev/stdin"))
    arguments[0] = str(system_path(profile.sops_executable))
    try:
        result = subprocess.run(
            arguments,
            input=encrypted,
            capture_output=True,
            check=True,
            timeout=15,
            env={"SOPS_AGE_KEY_FILE": str(profile.age_identity), "PATH": "/usr/bin:/bin"},
        )
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise ValueError("production vault entry could not be decrypted") from None


def read_production_handoff_principal(profile: ProductionIdentity) -> MachineCredential:
    """Open the reserved, age-encrypted copy of the enrolled Runner credential."""
    document = _read_vault_entry(profile, _HANDOFF_MACHINE_VAULT)
    if not isinstance(document, dict):
        raise ValueError("handoff machine credential must be a vault object")
    principal = MachineCredential.from_document(document)
    principal.assert_active()
    return principal


def read_production_session(
    profile: ProductionIdentity, manifest: LocalRunManifestV1
) -> tuple[SecretStr, str]:
    """Verify vault scope and keep the trading secret in the local process."""
    alias = manifest.credential_ref
    # LocalRunManifestV1 already validates this alias; reject traversal independently.
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", alias) is None:
        raise ValueError("invalid production vault alias")
    entry_data = _read_vault_entry(profile, f"{alias}.enc")
    if not isinstance(entry_data, dict) or set(entry_data) != {alias}:
        raise ValueError("production vault entry has an unexpected credential alias")
    credential = entry_data[alias]
    if (
        not isinstance(credential, dict)
        or set(credential) != {"api_key", "api_secret", "permission_scope", "scope_digest"}
        or not isinstance(credential["api_key"], str)
        or credential["api_key"].lower() != manifest.account.wallet_address
        or credential["permission_scope"] != "trade_no_withdraw"
        or credential["scope_digest"] != manifest.account_identity.scope_digest
    ):
        raise ValueError("production vault wallet or trading scope differs")
    address = session_address(credential["api_secret"])
    _log.info("local_credential_decrypted", run_id=str(manifest.run_id), credential_id=alias)
    return SecretStr(credential["api_secret"]), address


def read_registered_session_address(
    profile: ProductionIdentity, manifest: LocalRunManifestV1
) -> str:
    """Return only the public address for the read-only startup check."""
    _, address = read_production_session(profile, manifest)
    return address
