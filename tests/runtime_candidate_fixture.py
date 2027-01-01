"""A checkout with one declared candidate, its publication and both signed acceptances."""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from scripts import generate_runtime_admission_vectors as cases
from scripts.runtime_candidate_inputs import ACCEPTANCE, CUSTOS
from scripts.runtime_candidate_promote import Observation
from tests.signed_file_fixture import Authority, workflow_run

NOW = datetime(2026, 10, 1, tzinfo=UTC)
PUBLICATION = Path("docs/authority/publication.json")
CRUCIBLE = "tesseract-trading-ltd/crucible-rust"
RUN_A = workflow_run(CRUCIBLE, "accept-custos-runtime-candidate.yml")
RUN_B = workflow_run(CUSTOS, "accept-runtime-candidate.yml")
POLICY = {
    "schema_version": 1,
    "versions": [
        {
            "approval_mode": "self",
            "cooling_period_hours": 24,
            "effective_at": "2026-01-01T00:00:00Z",
        }
    ],
}


def encode(value: object) -> bytes:
    return json.dumps(value, indent=2).encode()


def git(root: Path, *args: str, at: str = "2026-01-02T00:00:00Z") -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=root,
        env={
            "PATH": "/usr/bin:/bin",
            "GIT_AUTHOR_DATE": at,
            "GIT_COMMITTER_DATE": at,
            "GIT_CONFIG_GLOBAL": "/dev/null",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def index_of(*platforms: str) -> bytes:
    """An image index as the builder writes it, with one attestation."""
    names = {"linux/amd64": "9" * 64, "linux/arm64": "8" * 64}
    rows = [
        {
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "digest": "sha256:" + names[platform],
            "size": 10,
            "platform": dict(zip(("os", "architecture"), platform.split("/"), strict=True)),
        }
        for platform in platforms
    ]
    attestation = {**rows[0], "platform": {"os": "unknown", "architecture": "unknown"}}
    return encode(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [*rows, {**attestation, "digest": "sha256:" + "7" * 64}],
        }
    )


INDEX = index_of("linux/amd64", "linux/arm64")
HEX = hashlib.sha256(INDEX).hexdigest()


def observation(index: bytes = INDEX, digest: str = HEX) -> Observation:
    rows = [{"critical": {"image": {"docker-manifest-digest": "sha256:" + digest}}}]
    return Observation(index, encode(rows))


class Checkout:
    """Change ``a``, ``b``, ``declaration`` or ``publication``, then call ``commit``."""

    def __init__(self, root: Path, authority: Authority, *, tag: str | None = "v0.9.0") -> None:
        self.root, self.authority = root, authority
        self.run_a, self.run_b = dict(RUN_A), dict(RUN_B)
        root.mkdir(parents=True, exist_ok=True)
        git(root, "init", "-q", "-b", "main")
        (root / "source").write_text("candidate")
        git(root, "add", ".")
        git(root, "commit", "-qm", "source")
        self.source = git(root, "rev-parse", "HEAD")
        ref = f"refs/tags/{tag}" if tag else "refs/heads/main"
        if tag:
            git(root, "tag", tag)
        release = ".github/workflows/release.yml"
        asset = {"path": "x.json", "sha256": "1" * 64, "size_bytes": 1}
        self.publication: dict[str, Any] = {
            "schema_version": 1,
            "receipt_id": "CUSTOS-V1-TEAM-IMAGE-PUBLICATION-V1",
            "status": "IMAGE_PUBLISHED_ATTESTED",
            "image_key": "custos",
            "image": {
                "repository": "ghcr.io/the-alephain-guild/custos",
                "digest": "sha256:" + HEX,
                "platforms": ["linux/amd64", "linux/arm64"],
            },
            "source": {"repository": CUSTOS, "revision": self.source},
            "workflow": {
                "repository": CUSTOS,
                "run_id": 1,
                "run_attempt": 1,
                "release_id": tag or "manual-1",
                "source_ref": ref,
                "workflow_file": release,
                "workflow_identity": f"https://github.com/{CUSTOS}/{release}@{ref}",
                "workflow_name": "Release",
                "trigger": "push" if tag else "workflow_dispatch",
                "oidc_issuer": "https://token.actions.githubusercontent.com",
                "cosign_version": "v3.1.3",
            },
            "evidence": dict.fromkeys(
                ("provenance", "sbom", "sigstore_bundle", "sigstore_signature_verification"), asset
            ),
            "production_ready": False,
            "remaining_gate": "deployed acceptance",
        }
        self.a = self.b = None
        self.b = self._bind(cases.tested())
        self.a = self._bind(cases.deployed("{}"))
        self.refer = True

    def _bind(self, document: dict[str, Any]) -> dict[str, Any]:
        text = json.dumps(document)
        text = text.replace(cases.SUBJECT["candidate_digest"], "sha256:" + HEX)
        text = text.replace(cases.SUBJECT["source_revision"], self.source)
        sha = hashlib.sha256(encode(self.publication)).hexdigest()
        return json.loads(text.replace("f" * 64, sha))

    def rebind(self) -> None:
        """After a change of the publication: pin its new bytes everywhere."""
        sha = hashlib.sha256(encode(self.publication)).hexdigest()
        for document in (self.a, self.b):
            document["candidate"]["publication_receipt_sha256"] = sha

    @property
    def declaration(self) -> dict[str, Any]:
        sha = hashlib.sha256(encode(self.publication)).hexdigest()
        digest = self.b["fixture_set_digest"]
        return {
            "candidate": copy.deepcopy(self.b["candidate"]),
            "publication_receipt": {"path": str(PUBLICATION), "sha256": sha},
            "acceptance_run_id": self.b["acceptance_run_id"],
            "fixture_set": {"reference": f"ghcr.io/example/fixtures@{digest}", "digest": digest},
            "target_runtime": copy.deepcopy(self.b["target_runtime"]),
        }

    @property
    def receipts(self) -> Path:
        return self.root / ACCEPTANCE / "receipts" / self.b["acceptance_run_id"]

    def write(self, path: Path, raw: bytes) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)

    def commit(self, declaration: dict[str, Any] | None = None) -> str:
        raw_b = encode(self.b)
        if self.refer:
            self.a["references"]["custos_runtime_acceptance"] = cases.reference(raw_b.decode())
        raw_a = encode(self.a)
        receipts = self.receipts.relative_to(self.root)
        self.write(PUBLICATION, encode(self.publication))
        self.write(
            ACCEPTANCE / "candidates" / f"{HEX}.json", encode(declaration or self.declaration)
        )
        self.write(ACCEPTANCE / "approval-policy.json", encode(POLICY))
        for name, raw, run in (
            ("crucible-acceptance", raw_a, self.run_a),
            ("custos-acceptance", raw_b, self.run_b),
        ):
            self.write(receipts / f"{name}.json", raw)
            self.write(receipts / f"{name}.sigstore.json", self.authority.sign(raw, run))
        return self.settle()

    def settle(self) -> str:
        """Commit what is in the checkout to main and fetch main."""
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", "inputs")
        git(self.root, "update-ref", "refs/remotes/origin/main", "HEAD")
        return git(self.root, "rev-parse", "HEAD")
