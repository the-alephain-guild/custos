"""Sign files the way a GitHub workflow does, under one local authority made for the test."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from sigstore.verify import policy

from tests import sigstore_crypto_fixture as crypto

ISSUER = "https://token.actions.githubusercontent.com"
OIDS = {
    "issuer": policy.OIDCIssuerV2.oid,
    "repository": policy.OIDCSourceRepositoryURI.oid,
    "revision": policy.OIDCSourceRepositoryDigest.oid,
    "source_ref": policy.OIDCSourceRepositoryRef.oid,
    "trigger": policy.OIDCBuildTrigger.oid,
    "runner_environment": policy.OIDCRunnerEnvironment.oid,
}


def workflow_run(repository: str, workflow: str, **changes: str) -> dict[str, str]:
    """What a certificate says of a run by hand on main, on a hosted machine."""
    return {
        "issuer": ISSUER,
        "identity": f"https://github.com/{repository}/.github/workflows/{workflow}@refs/heads/main",
        "repository": f"https://github.com/{repository}",
        "revision": "4" * 40,
        "source_ref": "refs/heads/main",
        "trigger": "workflow_dispatch",
        "runner_environment": "github-hosted",
        **changes,
    }


class Authority:
    """A certificate authority with its logs. No key of it leaves the test."""

    def __init__(self) -> None:
        self.now = datetime.now(UTC).replace(microsecond=0)
        self._root, self._ct, self._rekor = (
            ec.generate_private_key(ec.SECP256R1()) for _ in range(3)
        )
        self._certificate = crypto._root_certificate(self._root, now=self.now)
        self.trusted_root = crypto._trusted_root_bytes(
            root_certificate=self._certificate,
            rekor_key=self._rekor.public_key(),
            ct_key=self._ct.public_key(),
            now=self.now,
        )

    def sign(self, payload: bytes, run: dict[str, str | None]) -> bytes:
        """A bundle over the payload. A claim set to None is left out of the certificate."""
        key = ec.generate_private_key(ec.SECP256R1())
        claims: dict[Any, str] = {
            OIDS[name]: value for name, value in run.items() if name in OIDS and value is not None
        }
        certificate = crypto._leaf_certificate(
            root_key=self._root,
            root_certificate=self._certificate,
            leaf_key=key,
            ct_key=self._ct,
            now=self.now,
            identity=str(run["identity"]),
            issuer=ISSUER,
            workflow_claims=claims,
        )
        return crypto._bundle_bytes(
            payload=payload,
            signature=key.sign(payload, ec.ECDSA(hashes.SHA256())),
            certificate=certificate,
            rekor_key=self._rekor,
            integrated_time=int(self.now.timestamp()),
            raw_blob=True,
        )
