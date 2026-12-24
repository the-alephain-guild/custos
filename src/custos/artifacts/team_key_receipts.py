"""Verify a runtime acceptance that a team-held key signed instead of GitHub.

This is a fallback for when the GitHub workflow cannot run. It covers the deployed
acceptance only: the runtime's own acceptance, the promotion and the image signatures
keep GitHub as their only issuer.

The list of trusted keys is part of the released code and is empty, so every receipt
signed this way is refused. Adding a key is a separate, reviewed change.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from custos.contracts.runtime_admission_inputs import InputError
from custos.contracts.runtime_candidate_receipts import DEPLOYED, KeySigner

if TYPE_CHECKING:
    from sigstore._internal.trust import RekorKeyring

BUNDLE_MEDIA_TYPE = "application/vnd.dev.sigstore.bundle.v0.3+json"
MAX_BUNDLE_BYTES = 256 * 1024
KEY_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")


@dataclass(frozen=True, slots=True)
class TrustedKey:
    """One reviewed P-256 public key and the only role it may sign for."""

    role: str
    key_id: str
    public_key_pem: str

    def __post_init__(self) -> None:
        if self.role != DEPLOYED.name or KEY_ID.fullmatch(self.key_id) is None:
            raise ValueError("a team key may sign the deployed acceptance only")
        self.load()

    def load(self) -> ec.EllipticCurvePublicKey:
        key = serialization.load_pem_public_key(self.public_key_pem.encode("ascii"))
        if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name != "secp256r1":
            raise ValueError("a team key is a P-256 public key")
        return key

    @property
    def der_sha256(self) -> bytes:
        der = self.load().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        return hashlib.sha256(der).digest()


# Role to key. Empty on purpose: nothing signed by a team key is accepted.
TRUSTED_TEAM_KEYS: Mapping[str, TrustedKey] = MappingProxyType({})


def verify_team_receipt(
    raw: bytes,
    bundle: bytes,
    *,
    rekor_keyring: RekorKeyring,
    trusted_keys: Mapping[str, TrustedKey] = TRUSTED_TEAM_KEYS,
) -> KeySigner:
    """Prove which reviewed key signed these exact receipt bytes, without the network.

    The key comes from ``trusted_keys`` alone; the bundle's own hint only has to agree.
    The signature must also be recorded in the public transparency log, so a stolen key
    cannot be used without leaving a trace.
    """
    key = trusted_keys.get(DEPLOYED.name)
    if key is None or key.role != DEPLOYED.name:
        raise InputError("issuer_profile_not_trusted")
    try:
        _verify(raw, bundle, key, rekor_keyring)
    except Exception as error:
        # Sigstore raises many types here, and none of them is a pass.
        raise InputError("receipt_a_signature_invalid") from error
    return KeySigner(key.key_id, key.der_sha256.hex())


def _verify(raw: bytes, bundle: bytes, key: TrustedKey, keyring: RekorKeyring) -> None:
    from sigstore.models import LogEntry

    if len(bundle) > MAX_BUNDLE_BYTES:
        raise ValueError("bundle is too large")
    value = json.loads(bundle, object_pairs_hook=_unique)
    material, message = value["verificationMaterial"], value["messageSignature"]
    hint = base64.b64encode(key.der_sha256).decode()
    if (
        value["mediaType"] != BUNDLE_MEDIA_TYPE
        or set(value) != {"mediaType", "verificationMaterial", "messageSignature"}
        or material.get("publicKey") != {"hint": hint}
        or {"certificate", "x509CertificateChain"} & set(material)
        or len(material["tlogEntries"]) != 1
    ):
        raise ValueError("bundle shape differs")

    digest = hashlib.sha256(raw).digest()
    stated = message["messageDigest"]
    if stated["algorithm"] != "SHA2_256" or _decode(stated["digest"]) != digest:
        raise ValueError("bundle is for other bytes")
    signature = _decode(message["signature"])
    try:
        key.load().verify(signature, raw, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature as error:
        raise ValueError("signature differs") from error

    # The inclusion proof, its signed checkpoint and the log's own promise.
    entry = LogEntry._from_dict_rekor(material["tlogEntries"][0])
    if not entry.inclusion_promise:
        raise ValueError("the log's inclusion promise is missing")
    entry._verify(keyring)

    # The entry has to record this signature by this key over these bytes.
    body = json.loads(_decode(entry.body), object_pairs_hook=_unique)
    recorded = body["spec"]["signature"]
    logged_key = serialization.load_pem_public_key(_decode(recorded["publicKey"]["content"]))
    if (
        (body["kind"], body["apiVersion"]) != ("hashedrekord", "0.0.1")
        or body["spec"]["data"]["hash"] != {"algorithm": "sha256", "value": digest.hex()}
        or _decode(recorded["content"]) != signature
        or logged_key != key.load()
    ):
        raise ValueError("log entry is for another signature")


def _decode(value: str) -> bytes:
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, TypeError) as error:
        raise ValueError("value is not base64") from error


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result
