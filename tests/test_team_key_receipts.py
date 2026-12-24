"""A receipt signed by a team key: refused as shipped, and checked in full once a key is listed."""

from __future__ import annotations

import base64
import copy
import hashlib
import json

import pytest
import rfc8785
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sigstore._internal.trust import Keyring, RekorKeyring
from sigstore_protobuf_specs.dev.sigstore.common import v1 as common

from custos.artifacts.team_key_receipts import (
    TRUSTED_TEAM_KEYS,
    TrustedKey,
    verify_team_receipt,
)
from custos.contracts.runtime_admission_inputs import InputError
from custos.contracts.runtime_candidate_receipts import KeySigner, issuer_issue

RAW = b'{"example":"receipt bytes"}'


def b64(value: bytes) -> str:
    return base64.b64encode(value).decode()


def spki(key: ec.EllipticCurvePrivateKey, encoding=serialization.Encoding.DER) -> bytes:
    return key.public_key().public_bytes(encoding, serialization.PublicFormat.SubjectPublicKeyInfo)


def sign(key: ec.EllipticCurvePrivateKey, data: bytes) -> bytes:
    return key.sign(data, ec.ECDSA(hashes.SHA256()))


class Log:
    """A one-entry transparency log with its own key, in the format of the public one."""

    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.key_id = hashlib.sha256(spki(self.key)).digest()
        self.keyring = RekorKeyring(
            Keyring(
                [
                    common.PublicKey(
                        raw_bytes=spki(self.key),
                        key_details=common.PublicKeyDetails.PKIX_ECDSA_P256_SHA_256,
                    )
                ]
            )
        )

    def record(self, raw: bytes, signature: bytes, key: ec.EllipticCurvePrivateKey) -> dict:
        body = rfc8785.dumps(
            {
                "apiVersion": "0.0.1",
                "kind": "hashedrekord",
                "spec": {
                    "data": {
                        "hash": {"algorithm": "sha256", "value": hashlib.sha256(raw).hexdigest()}
                    },
                    "signature": {
                        "content": b64(signature),
                        "publicKey": {"content": b64(spki(key, serialization.Encoding.PEM))},
                    },
                },
            }
        )
        root = hashlib.sha256(b"\x00" + body).digest()
        note = f"example.log - 1\n1\n{b64(root)}\n"
        checkpoint = (
            f"{note}\n\u2014 example.log {b64(self.key_id[:4] + sign(self.key, note.encode()))}\n"
        )
        promise = rfc8785.dumps(
            {
                "body": b64(body),
                "integratedTime": 1766534400,
                "logID": self.key_id.hex(),
                "logIndex": 0,
            }
        )
        return {
            "logIndex": "0",
            "logId": {"keyId": b64(self.key_id)},
            "kindVersion": {"kind": "hashedrekord", "version": "0.0.1"},
            "integratedTime": "1766534400",
            "inclusionPromise": {"signedEntryTimestamp": b64(sign(self.key, promise))},
            "inclusionProof": {
                "logIndex": "0",
                "rootHash": b64(root),
                "treeSize": "1",
                "hashes": [],
                "checkpoint": {"envelope": checkpoint},
            },
            "canonicalizedBody": b64(body),
        }


LOG = Log()
TEAM = ec.generate_private_key(ec.SECP256R1())
OTHER = ec.generate_private_key(ec.SECP256R1())


def trusted(key: ec.EllipticCurvePrivateKey = TEAM) -> dict[str, TrustedKey]:
    pem = spki(key, serialization.Encoding.PEM).decode()
    return {"crucible_acceptance": TrustedKey("crucible_acceptance", "team-a-v1", pem)}


def bundle(raw: bytes = RAW, key: ec.EllipticCurvePrivateKey = TEAM, log: Log = LOG) -> dict:
    signature = sign(key, raw)
    return {
        "mediaType": "application/vnd.dev.sigstore.bundle.v0.3+json",
        "verificationMaterial": {
            "publicKey": {"hint": b64(hashlib.sha256(spki(key)).digest())},
            "tlogEntries": [log.record(raw, signature, key)],
        },
        "messageSignature": {
            "messageDigest": {
                "algorithm": "SHA2_256",
                "digest": b64(hashlib.sha256(raw).digest()),
            },
            "signature": b64(signature),
        },
    }


def check(value: dict, *, raw: bytes = RAW, keys=None) -> KeySigner:
    return verify_team_receipt(
        raw,
        json.dumps(value).encode(),
        rekor_keyring=LOG.keyring,
        trusted_keys=trusted() if keys is None else keys,
    )


def test_shipped_list_is_empty_and_refuses_a_good_signature():
    assert dict(TRUSTED_TEAM_KEYS) == {}
    with pytest.raises(InputError, match="issuer_profile_not_trusted"):
        verify_team_receipt(RAW, json.dumps(bundle()).encode(), rekor_keyring=LOG.keyring)


def test_listed_key_is_proven():
    assert check(bundle()) == KeySigner("team-a-v1", hashlib.sha256(spki(TEAM)).hexdigest())


def _without_log(value):
    value["verificationMaterial"]["tlogEntries"] = []


def _without_promise(value):
    del value["verificationMaterial"]["tlogEntries"][0]["inclusionPromise"]


def _entry_of_another_signature(value):
    value["verificationMaterial"]["tlogEntries"] = [LOG.record(RAW, sign(TEAM, RAW), TEAM)]


def _entry_of_another_key(value):
    signature = base64.b64decode(value["messageSignature"]["signature"])
    value["verificationMaterial"]["tlogEntries"] = [LOG.record(RAW, signature, OTHER)]


def _entry_of_another_log(value):
    signature = base64.b64decode(value["messageSignature"]["signature"])
    value["verificationMaterial"]["tlogEntries"] = [Log().record(RAW, signature, TEAM)]


def _changed_root(value):
    proof = value["verificationMaterial"]["tlogEntries"][0]["inclusionProof"]
    proof["rootHash"] = b64(b"\x01" * 32)


def _with_certificate(value):
    value["verificationMaterial"]["certificate"] = {"rawBytes": b64(b"certificate")}


def _another_hint(value):
    value["verificationMaterial"]["publicKey"] = {"hint": b64(b"\x01" * 32)}


def _another_media_type(value):
    value["mediaType"] = "application/vnd.dev.sigstore.bundle+json;version=0.1"


def _extra_field(value):
    value["dsseEnvelope"] = {}


@pytest.mark.parametrize(
    "change",
    [
        _without_log,
        _without_promise,
        _entry_of_another_signature,
        _entry_of_another_key,
        _entry_of_another_log,
        _changed_root,
        _with_certificate,
        _another_hint,
        _another_media_type,
        _extra_field,
    ],
)
def test_changed_bundle_is_refused(change):
    value = copy.deepcopy(bundle())
    change(value)
    with pytest.raises(InputError, match="receipt_a_signature_invalid"):
        check(value)


def test_other_bytes_and_other_keys_are_refused():
    for value, raw, keys in (
        (bundle(), RAW + b" ", None),
        (bundle(key=OTHER), RAW, None),
        (bundle(), RAW, trusted(OTHER)),
    ):
        with pytest.raises(InputError, match="receipt_a_signature_invalid"):
            check(value, raw=raw, keys=keys)


def test_only_the_deployed_acceptance_can_have_a_team_key():
    pem = spki(TEAM, serialization.Encoding.PEM).decode()
    for role in ("custos_acceptance", "custos_promotion", "custos_image"):
        with pytest.raises(ValueError, match="deployed acceptance only"):
            TrustedKey(role, "team-a-v1", pem)
    wide = ec.generate_private_key(ec.SECP384R1())
    with pytest.raises(ValueError, match="P-256"):
        trusted(wide)


def test_issuer_statement_must_name_the_proven_and_listed_key():
    signer = KeySigner("team-a-v1", hashlib.sha256(spki(TEAM)).hexdigest())
    other = KeySigner("team-a-v1", hashlib.sha256(spki(OTHER)).hexdigest())

    def issue(role="crucible_acceptance", stated=signer, proven=signer, listed=signer):
        value = {
            "profile": "team_kms",
            "role": role,
            "signing_key_id": stated.key_id,
            "signing_public_key_sha256": stated.public_key_sha256,
        }
        team = {} if listed is None else {role: listed}
        return issuer_issue(value, proven, "mismatch", trusted_team_signers=team)

    assert issue() is None
    assert issue(listed=None) == "issuer_profile_not_trusted"
    assert issue(role="custos_acceptance") == "issuer_profile_not_trusted"
    assert issue(role="custos_promotion") == "issuer_profile_not_trusted"
    assert issue(stated=other) == issue(proven=other) == issue(listed=other) == "mismatch"
