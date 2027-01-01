#!/usr/bin/env python3
"""Read the reviewed inputs for one runtime candidate from this checkout.

A workflow is told only which candidate it is for. Everything else about the candidate
comes from its declaration on main and from the publication receipt that it pins.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from custos.contracts.runtime_admission_inputs import (
    CANDIDATE_REPOSITORY,
    DIGEST,
    PLATFORMS,
    RELATIVE_PATH,
    REVISION,
    SHA,
    InputError,
    closed,
    parse_declaration,
    parse_document,
    text,
)

CUSTOS = "the-alephain-guild/custos"
ACCEPTANCE = Path("docs/authority/runtime-acceptance")
RELEASE = ".github/workflows/release.yml"
COUNT = {"type": "integer", "minimum": 1}
ASSET = closed(path=RELATIVE_PATH, sha256=SHA, size_bytes=COUNT)
PUBLICATION = closed(
    schema_version={"const": 1},
    receipt_id={"const": "CUSTOS-V1-TEAM-IMAGE-PUBLICATION-V1"},
    status={"const": "IMAGE_PUBLISHED_ATTESTED"},
    image_key={"const": "custos"},
    image=closed(
        repository={"const": CANDIDATE_REPOSITORY}, digest=DIGEST, platforms={"const": PLATFORMS}
    ),
    source=closed(repository={"const": CUSTOS}, revision=REVISION),
    workflow=closed(
        repository={"const": CUSTOS},
        run_id=COUNT,
        run_attempt=COUNT,
        release_id=text("[a-z0-9][a-z0-9._-]{0,127}"),
        source_ref=text(r"refs/(heads/main|tags/v[0-9]+\.[0-9]+\.[0-9]+)"),
        workflow_file={"const": RELEASE},
        workflow_identity={"type": "string"},
        workflow_name={"const": "Release"},
        trigger={"enum": ["workflow_dispatch", "push"]},
        oidc_issuer={"const": "https://token.actions.githubusercontent.com"},
        cosign_version=text(r"v[0-9]+\.[0-9]+\.[0-9]+"),
    ),
    evidence=closed(
        provenance=ASSET,
        sbom=ASSET,
        sigstore_bundle=ASSET,
        sigstore_signature_verification=ASSET,
    ),
    production_ready={"const": False},
    remaining_gate={"type": "string"},
)


@dataclass(frozen=True, slots=True)
class Candidate:
    path: Path
    declaration: dict[str, Any]
    publication: dict[str, Any]
    publication_size: int

    @property
    def bound(self) -> dict[str, Any]:
        return self.declaration["candidate"]

    @property
    def receipts(self) -> Path:
        """Where both acceptances of this run are kept. A renewal is another run."""
        return ACCEPTANCE / "receipts" / self.declaration["acceptance_run_id"]

    def outputs(self) -> dict[str, str]:
        """What a workflow needs to verify the candidate image and its source."""
        built = self.publication["workflow"]
        return {
            "declaration": str(self.path),
            "receipts": str(self.receipts),
            "digest": self.bound["digest"],
            "reference": f"{self.bound['repository']}@{self.bound['digest']}",
            "source_revision": self.bound["source_revision"],
            "source_ref": built["source_ref"],
            "build_identity": built["workflow_identity"],
            "build_trigger": built["trigger"],
        }


def read_file(root: Path, relative: Path) -> bytes:
    """Read a regular file that belongs to the checkout, never through a link."""
    path = root / relative
    if not path.is_file() or path.resolve() != root.resolve() / relative:
        raise InputError(f"file_unavailable:{relative}")
    return path.read_bytes()


def _publication(raw: bytes) -> dict[str, Any]:
    value = parse_document(raw, PUBLICATION)
    built = value["workflow"]
    ref = built["source_ref"]
    tagged = ref != "refs/heads/main"
    if (
        built["trigger"] != ("push" if tagged else "workflow_dispatch")
        or built["workflow_identity"] != f"https://github.com/{CUSTOS}/{RELEASE}@{ref}"
        or (tagged and built["release_id"] != ref.removeprefix("refs/tags/"))
    ):
        raise InputError("publication_identity_mismatch")
    return value


def load(candidate: str, root: Path | None = None) -> Candidate:
    """Load the candidate named by the 64 hexadecimal digits of its image digest."""
    root = root or Path.cwd()
    if not re.fullmatch("[0-9a-f]{64}", candidate):
        raise InputError("image_digest_malformed")
    path = ACCEPTANCE / "candidates" / f"{candidate}.json"
    declaration = parse_declaration(read_file(root, path))
    bound, pinned = declaration["candidate"], declaration["publication_receipt"]
    raw = read_file(root, Path(pinned["path"]))
    if hashlib.sha256(raw).hexdigest() != pinned["sha256"]:
        raise InputError("candidate_binding_mismatch")
    publication = _publication(raw)
    if (
        bound["digest"] != f"sha256:{candidate}"
        or publication["image"]["digest"] != bound["digest"]
        or publication["source"]["revision"] != bound["source_revision"]
    ):
        raise InputError("candidate_binding_mismatch")
    return Candidate(path, declaration, publication, len(raw))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True, help="64 hexadecimal digits")
    args = parser.parse_args(argv)
    try:
        outputs = load(args.candidate).outputs()
    except (InputError, OSError) as error:
        print(f"runtime candidate inputs refused: {error}", file=sys.stderr)
        return 2
    lines = "".join(f"{name}={value}\n" for name, value in outputs.items())
    if target := os.environ.get("GITHUB_OUTPUT"):
        with open(target, "a", encoding="utf-8") as stream:
            stream.write(lines)
    print(lines, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
