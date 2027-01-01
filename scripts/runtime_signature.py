"""The signature check of the runner, for the scripts that prepare and sign its files."""

from __future__ import annotations

from pathlib import Path

from custos.core.signed_admission import (
    BUNDLE,
    MAX_BUNDLE_BYTES,
    MAX_FILE_BYTES,
    SignatureRefused,
    signer_of,
    unique_members,
)

__all__ = [
    "BUNDLE",
    "MAX_BUNDLE_BYTES",
    "MAX_FILE_BYTES",
    "SignatureRefused",
    "production_trusted_root",
    "signer_of",
    "unique_members",
]


def production_trusted_root() -> bytes:
    """The current public Sigstore root, fetched and checked through its update protocol."""
    from sigstore._internal.tuf import DEFAULT_TUF_URL, TrustUpdater

    try:
        return Path(TrustUpdater(DEFAULT_TUF_URL).get_trusted_root_path()).read_bytes()
    except Exception as error:
        raise SignatureRefused(f"no trusted root: {error}") from error
