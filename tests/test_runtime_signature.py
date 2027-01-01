"""A signature counts only when it holds and says exactly who made it."""

from __future__ import annotations

import json
import socket

import pytest

from custos.contracts.runtime_candidate_receipts import CertificateSigner
from scripts.runtime_signature import MAX_BUNDLE_BYTES, SignatureRefused, signer_of
from tests.signed_file_fixture import OIDS, Authority, workflow_run

PAYLOAD = b'{"example": true}\n'
RUN = workflow_run("example/fixture", "accept.yml")


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected network access")

    monkeypatch.setattr(socket, "getaddrinfo", unexpected)
    monkeypatch.setattr(socket.socket, "connect", unexpected)


@pytest.fixture(scope="module")
def authority() -> Authority:
    return Authority()


def test_the_signer_is_what_the_certificate_states(authority: Authority) -> None:
    run = {
        name: f"https://github.com/example/{name}" if name == "repository" else f"some {name}"
        for name in OIDS
    }
    run["identity"] = RUN["identity"]
    signer = signer_of(PAYLOAD, authority.sign(PAYLOAD, run), authority.trusted_root)
    assert signer == CertificateSigner(
        issuer="some issuer",
        identity=RUN["identity"],
        repository="example/repository",
        revision="some revision",
        source_ref="some source_ref",
        trigger="some trigger",
        runner_environment="some runner_environment",
    )


def test_other_bytes_and_another_authority_are_refused(authority: Authority) -> None:
    bundle = authority.sign(PAYLOAD, RUN)
    with pytest.raises(SignatureRefused, match="does not hold"):
        signer_of(PAYLOAD + b" ", bundle, authority.trusted_root)
    with pytest.raises(SignatureRefused, match="does not hold"):
        signer_of(PAYLOAD, bundle, Authority().trusted_root)


@pytest.mark.parametrize("claim", sorted(OIDS))
def test_every_claim_has_to_be_there(authority: Authority, claim: str) -> None:
    bundle = authority.sign(PAYLOAD, {**RUN, claim: None})
    with pytest.raises(SignatureRefused, match="no readable"):
        signer_of(PAYLOAD, bundle, authority.trusted_root)


def test_a_repository_elsewhere_is_refused(authority: Authority) -> None:
    run = {**RUN, "repository": "https://gitlab.com/example/fixture"}
    with pytest.raises(SignatureRefused, match="no single GitHub workflow"):
        signer_of(PAYLOAD, authority.sign(PAYLOAD, run), authority.trusted_root)


def _changed(bundle: bytes, change) -> bytes:
    value = json.loads(bundle)
    change(value)
    return json.dumps(value).encode()


@pytest.mark.parametrize(
    "change",
    [
        lambda b: b.update(mediaType="application/vnd.dev.sigstore.bundle+json;version=0.2"),
        lambda b: b.pop("messageSignature"),
        lambda b: b["verificationMaterial"].pop("certificate"),
        lambda b: b["verificationMaterial"]["tlogEntries"].clear(),
        lambda b: b["verificationMaterial"]["tlogEntries"].append(
            b["verificationMaterial"]["tlogEntries"][0]
        ),
        lambda b: b["verificationMaterial"]["tlogEntries"][0]["kindVersion"].update(kind="dsse"),
        lambda b: b["verificationMaterial"]["tlogEntries"][0]["kindVersion"].update(
            version="0.0.2"
        ),
        lambda b: b["verificationMaterial"]["tlogEntries"][0].pop("inclusionProof"),
    ],
)
def test_only_one_form_of_bundle_is_read(authority: Authority, change) -> None:
    bundle = _changed(authority.sign(PAYLOAD, RUN), change)
    with pytest.raises(SignatureRefused, match="another form"):
        signer_of(PAYLOAD, bundle, authority.trusted_root)


@pytest.mark.parametrize("bundle", [b"", b"[]", b"{}", b"null", b"\xff", b'{"a":1,"a":1}'])
def test_what_is_no_bundle_is_refused(authority: Authority, bundle: bytes) -> None:
    with pytest.raises(SignatureRefused, match="another form"):
        signer_of(PAYLOAD, bundle, authority.trusted_root)


def test_a_repeated_member_is_refused(authority: Authority) -> None:
    bundle = authority.sign(PAYLOAD, RUN)
    again = bundle.replace(b'{"mediaType"', b'{"mediaType": "x", "mediaType"', 1)
    assert again != bundle
    with pytest.raises(SignatureRefused, match="another form"):
        signer_of(PAYLOAD, again, authority.trusted_root)


def test_the_bundle_fits_into_a_promotion(authority: Authority) -> None:
    bundle = authority.sign(PAYLOAD, RUN)
    padding = b" " * (MAX_BUNDLE_BYTES - len(bundle))
    signer_of(PAYLOAD, bundle + padding, authority.trusted_root)
    with pytest.raises(SignatureRefused, match="too large"):
        signer_of(PAYLOAD, bundle + padding + b" ", authority.trusted_root)
