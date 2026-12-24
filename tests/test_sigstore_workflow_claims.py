"""Probe the installed Sigstore verifier with ephemeral local test bundles."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest
from sigstore.errors import VerificationError
from sigstore.verify.policy import OIDCBuildTrigger, OIDCRunnerEnvironment, OIDCSourceRepositoryRef

from custos.artifacts.policy import SigstoreIdentityV1
from custos.artifacts.sigstore_verifier import _load_sigstore_bindings, _trusted_root_from_bytes
from tests.sigstore_crypto_fixture import build_offline_blob_fixture

PAYLOAD = b"offline receipt policy test"
IDENTITY = SigstoreIdentityV1(
    source_repository="https://github.com/example/fixture",
    issuer="https://issuer.example.invalid",
    workflow_identity="https://github.com/example/fixture/.github/workflows/test.yml@refs/heads/main",
)
REQUIREMENTS = (
    OIDCRunnerEnvironment("github-hosted"),
    OIDCBuildTrigger("workflow_dispatch"),
    OIDCSourceRepositoryRef("refs/heads/main"),
)
CLAIMS = {
    OIDCRunnerEnvironment.oid: "github-hosted",
    OIDCBuildTrigger.oid: "workflow_dispatch",
    OIDCSourceRepositoryRef.oid: "refs/heads/main",
}


def verify(tmp_path: Path, claims: dict) -> None:
    path, root = build_offline_blob_fixture(tmp_path, PAYLOAD, IDENTITY, workflow_claims=claims)
    bindings = _load_sigstore_bindings()
    verifier = bindings.Verifier(
        rekor=bindings.RekorClient("https://offline.invalid"),
        trusted_root=_trusted_root_from_bytes(bindings, root),
    )
    policy = bindings.AllOf(
        [
            bindings.Identity(identity=IDENTITY.workflow_identity, issuer=IDENTITY.issuer),
            bindings.GitHubWorkflowRepository("example/fixture"),
            *REQUIREMENTS,
        ]
    )
    verifier.verify_artifact(PAYLOAD, bindings.Bundle.from_json(path.read_bytes()), policy)


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected network access during offline verification")

    monkeypatch.setattr(socket, "getaddrinfo", unexpected)
    monkeypatch.setattr(socket.socket, "connect", unexpected)
    monkeypatch.setattr(socket.socket, "connect_ex", unexpected)


def test_all_three_claims_are_verified_offline(tmp_path: Path) -> None:
    verify(tmp_path, CLAIMS)


@pytest.mark.parametrize("policy", REQUIREMENTS, ids=lambda policy: type(policy).__name__)
@pytest.mark.parametrize("missing", [False, True], ids=["mismatch", "absent"])
def test_each_workflow_claim_is_required(tmp_path: Path, policy, missing: bool) -> None:
    claims = CLAIMS.copy()
    if missing:
        del claims[policy.oid]
    else:
        claims[policy.oid] = "not-the-selected-value"
    with pytest.raises(VerificationError, match=type(policy).__name__):
        verify(tmp_path, claims)
