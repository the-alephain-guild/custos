"""Read the signed files of a runtime admission: a promotion, an acceptance, a revocation list.

A runner and the workflows that sign these files read them with the same code. ``cosign``
has no option for the kind of machine that signed, and a signature that only ``cosign``
can check is of no use to a runner.
"""

from __future__ import annotations

import json
from typing import Any

from cryptography import x509
from pyasn1.codec.der.decoder import decode as der_decode
from pyasn1.type.char import UTF8String

from custos.artifacts.sigstore_verifier import _load_sigstore_bindings, _trusted_root_from_bytes
from custos.contracts.runtime_admission_inputs import (
    InputError,
    RevocationList,
    parse_revocation_list,
)
from custos.contracts.runtime_candidate_receipts import (
    CUSTOS,
    GITHUB_ISSUER,
    MAIN,
    Acceptance,
    CertificateSigner,
    Promotion,
    issuer_issue,
    parse_acceptance,
    parse_promotion,
)

BUNDLE = "application/vnd.dev.sigstore.bundle.v0.3+json"
# A promotion carries each bundle as at most 400,000 characters of base64.
MAX_BUNDLE_BYTES = 300_000
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_PROMOTION_BYTES = 1024 * 1024
GITHUB = "https://github.com/"
REVOCATION_WORKFLOW = ".github/workflows/revoke-runtime-admission.yml"
REVOCATION_IDENTITY = f"{GITHUB}{CUSTOS}/{REVOCATION_WORKFLOW}@{MAIN}"
REVOCATION_TRIGGERS = ("workflow_dispatch", "schedule")


class SignatureRefused(ValueError):
    """The signature does not hold, or does not say who made it."""


class AdmissionRefused(InputError):
    """A signed file does not count. The code says which rule it failed."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(code)
        self.args = (f"{code}: {detail}" if detail else code,)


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
    from sigstore.verify import policy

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


def _signer_or_refuse(raw: bytes, bundle: bytes, trusted_root: bytes, code: str):
    try:
        return signer_of(raw, bundle, trusted_root)
    except SignatureRefused as error:
        raise AdmissionRefused(code, str(error)) from error


def _hold(issue: str | None) -> None:
    if issue:
        raise AdmissionRefused(issue)


def read_acceptance(raw: bytes, bundle: bytes, kind: str, trusted_root: bytes) -> Acceptance:
    """An acceptance counts by its signature, its content and its signer, in this order."""
    signer = _signer_or_refuse(raw, bundle, trusted_root, f"{kind}_signature_invalid")
    receipt = parse_acceptance(raw, kind)
    _hold(issuer_issue(receipt.value["issuer"], signer, f"{kind}_identity_mismatch"))
    return receipt


def read_promotion(raw: bytes, bundle: bytes, trusted_root: bytes) -> Promotion:
    """Verify the promotion and, on their own, both acceptances inside it. Not its age."""
    if len(raw) > MAX_PROMOTION_BYTES:
        raise AdmissionRefused("document_shape_differs", "the promotion is too large")
    signer = _signer_or_refuse(raw, bundle, trusted_root, "promotion_signature_invalid")
    promotion = parse_promotion(raw)
    _hold(issuer_issue(promotion.value["issuer"], signer, "promotion_identity_mismatch"))
    read_acceptance(promotion.deployed_raw, promotion.deployed_bundle, "receipt_a", trusted_root)
    read_acceptance(promotion.tested_raw, promotion.tested_bundle, "receipt_b", trusted_root)
    return promotion


def may_revoke(signer: CertificateSigner) -> bool:
    """The list names no signer, so the only one that may sign it is named here."""
    return signer.trigger in REVOCATION_TRIGGERS and signer == CertificateSigner(
        issuer=GITHUB_ISSUER,
        identity=REVOCATION_IDENTITY,
        repository=CUSTOS,
        revision=signer.revision,
        source_ref=MAIN,
        trigger=signer.trigger,
        runner_environment="github-hosted",
    )


def read_revocation_list(raw: bytes, bundle: bytes, trusted_root: bytes) -> RevocationList:
    """Verify a list and its signer. Its age and its number are for the reader to judge."""
    signer = _signer_or_refuse(raw, bundle, trusted_root, "revocation_signature_invalid")
    if not may_revoke(signer):
        raise AdmissionRefused("revocation_identity_mismatch")
    return parse_revocation_list(raw)
