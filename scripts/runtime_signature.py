"""Say who signed a file, checked with the signing library that the runner uses.

``cosign`` has no option for the kind of machine that signed, and a signature that
only ``cosign`` can check is of no use to a runner. So every runtime admission file is
also verified here, before it is relied on and again right after it is signed.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from cryptography import x509
from pyasn1.codec.der.decoder import decode as der_decode
from pyasn1.type.char import UTF8String
from sigstore.verify import policy

from custos.artifacts.sigstore_verifier import _load_sigstore_bindings, _trusted_root_from_bytes
from custos.contracts.runtime_candidate_receipts import CertificateSigner

BUNDLE = "application/vnd.dev.sigstore.bundle.v0.3+json"
# A promotion carries each bundle as at most 400,000 characters of base64.
MAX_BUNDLE_BYTES = 300_000
MAX_FILE_BYTES = 2 * 1024 * 1024
GITHUB = "https://github.com/"


class SignatureRefused(ValueError):
    """The signature does not hold, or does not say who made it."""


def unique_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """For ``json.loads``: refuse an object that repeats a member."""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("repeated member")
    return result


def _require_shape(bundle: bytes) -> None:
    """Accept one form only: a file signature, one certificate, one logged entry.

    The runner's library reads entries of the first Rekor log version only. Its entries
    are of version 0.0.1 and carry the time of signing.
    """
    try:
        value = json.loads(bundle, object_pairs_hook=unique_members)
        material = value["verificationMaterial"]
        (entry,) = material["tlogEntries"]
        holds = (
            value["mediaType"] == BUNDLE
            and "messageSignature" in value
            and "certificate" in material
            and entry["kindVersion"] == {"kind": "hashedrekord", "version": "0.0.1"}
            and bool(entry["inclusionProof"])
        )
    except (ValueError, KeyError, TypeError, RecursionError) as error:
        raise SignatureRefused("the signature bundle has another form") from error
    if not holds:
        raise SignatureRefused("the signature bundle has another form")


def _stated(certificate: x509.Certificate, claim: Any) -> str:
    """One statement by the certificate authority about the run that signed."""
    found = [row for row in certificate.extensions if row.oid == claim.oid]
    try:
        (extension,) = found
        value, rest = der_decode(extension.value.value, UTF8String())  # type: ignore[attr-defined]
    except Exception as error:
        raise SignatureRefused(f"the certificate has no readable {claim.__name__}") from error
    if rest:
        raise SignatureRefused(f"the certificate has no readable {claim.__name__}")
    return str(value)


def _signer(certificate: x509.Certificate) -> CertificateSigner:
    names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    identities = names.get_values_for_type(x509.UniformResourceIdentifier)
    source = _stated(certificate, policy.OIDCSourceRepositoryURI)
    if len(identities) != 1 or len(list(names)) != 1 or not source.startswith(GITHUB):
        raise SignatureRefused("the certificate names no single GitHub workflow")
    return CertificateSigner(
        issuer=_stated(certificate, policy.OIDCIssuerV2),
        identity=identities[0],
        repository=source.removeprefix(GITHUB),
        revision=_stated(certificate, policy.OIDCSourceRepositoryDigest),
        source_ref=_stated(certificate, policy.OIDCSourceRepositoryRef),
        trigger=_stated(certificate, policy.OIDCBuildTrigger),
        runner_environment=_stated(certificate, policy.OIDCRunnerEnvironment),
    )


class _ReadSigner:
    """Keep what the certificate says. The caller compares it, member by member."""

    signer: CertificateSigner

    def verify(self, cert: x509.Certificate) -> None:
        self.signer = _signer(cert)


def signer_of(payload: bytes, bundle: bytes, trusted_root: bytes) -> CertificateSigner:
    """Verify the signature over exactly these bytes and return what it proves.

    The answer says who signed, never whether that signer may.
    """
    if len(payload) > MAX_FILE_BYTES or len(bundle) > MAX_BUNDLE_BYTES:
        raise SignatureRefused("the file or its signature bundle is too large")
    _require_shape(bundle)
    bindings = _load_sigstore_bindings()
    read = _ReadSigner()
    try:
        parsed = bindings.Bundle.from_json(bundle)
        verifier = bindings.Verifier(
            rekor=bindings.RekorClient("https://offline.invalid"),
            trusted_root=_trusted_root_from_bytes(bindings, trusted_root),
        )
        verifier.verify_artifact(payload, parsed, read)
    except SignatureRefused:
        raise
    except Exception as error:
        raise SignatureRefused(f"the signature does not hold: {error}") from error
    return read.signer


def production_trusted_root() -> bytes:
    """The current public Sigstore root, fetched and checked through its update protocol."""
    from sigstore._internal.tuf import DEFAULT_TUF_URL, TrustUpdater

    try:
        return Path(TrustUpdater(DEFAULT_TUF_URL).get_trusted_root_path()).read_bytes()
    except Exception as error:
        raise SignatureRefused(f"no trusted root: {error}") from error
