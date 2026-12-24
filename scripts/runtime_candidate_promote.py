#!/usr/bin/env python3
"""Join both runtime acceptances of one candidate into a promotion, without touching the image.

``write`` checks everything a promotion claims and writes the unsigned document. ``check``
reads a signed promotion the way a runner has to: its own signature, then the signatures
of both acceptances inside it.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from custos.contracts.runtime_admission_inputs import PLATFORMS, InputError, parse_document
from custos.contracts.runtime_candidate_receipts import (
    GITHUB_ISSUER,
    MAIN,
    PROMOTION,
    Acceptance,
    Promotion,
    acceptance_clock_issue,
    approval,
    issuer_issue,
    parse_acceptance,
    parse_promotion,
)
from scripts.check_main_ancestry import HistoryUnavailable
from scripts.check_main_ancestry import check as check_source
from scripts.runtime_candidate_inputs import Candidate, load, read_file
from scripts.runtime_signature import (
    SignatureRefused,
    production_trusted_root,
    signer_of,
    unique_members,
)

# The runner reads no larger promotion.
MAX_PROMOTION_BYTES = 1024 * 1024
INDEXES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
SLOTS = {"receipt_a": "crucible-acceptance", "receipt_b": "custos-acceptance"}


class RuntimeCandidatePromotionError(ValueError):
    """The candidate may not be promoted. The code says which rule it failed."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


def _hold(issue: str | None) -> None:
    if issue:
        raise RuntimeCandidatePromotionError(issue)


@dataclass(frozen=True, slots=True)
class SignedReceipt:
    receipt: Acceptance
    raw: bytes
    bundle: bytes

    def embedded(self) -> dict[str, Any]:
        return {
            "sha256": self.receipt.sha256,
            "size_bytes": len(self.raw),
            "receipt_base64": base64.b64encode(self.raw).decode(),
            "sigstore_bundle_base64": base64.b64encode(self.bundle).decode(),
        }


def read_acceptance(raw: bytes, bundle: bytes, kind: str, trusted_root: bytes) -> SignedReceipt:
    """An acceptance counts by its signature, its content and its signer, in this order."""
    try:
        signer = signer_of(raw, bundle, trusted_root)
    except SignatureRefused as error:
        raise RuntimeCandidatePromotionError(f"{kind}_signature_invalid", str(error)) from error
    receipt = parse_acceptance(raw, kind)
    _hold(issuer_issue(receipt.value["issuer"], signer, f"{kind}_identity_mismatch"))
    return SignedReceipt(receipt, raw, bundle)


@dataclass(frozen=True, slots=True)
class Observation:
    """What the registry and ``cosign verify`` answered for the candidate, once."""

    index: bytes
    signature: bytes

    def digest(self) -> str:
        return "sha256:" + hashlib.sha256(self.index).hexdigest()

    def manifests(self) -> dict[str, str]:
        """Platform to manifest digest. Attestations have no platform and are left out."""
        value = json.loads(self.index, object_pairs_hook=unique_members)
        if value["mediaType"] not in INDEXES:
            raise ValueError("not an image index")
        rows = [
            (f"{row['platform']['os']}/{row['platform']['architecture']}", row["digest"])
            for row in value["manifests"]
        ]
        listed = [row for row in rows if row[0] in PLATFORMS]
        if len(dict(listed)) != len(listed):
            raise ValueError("a platform is listed twice")
        return dict(listed)

    def signed(self) -> set[str]:
        value = json.loads(self.signature, object_pairs_hook=unique_members)
        return {row["critical"]["image"]["docker-manifest-digest"] for row in value}


def _check_observation(seen: Observation, candidate: Candidate, *receipts: Acceptance) -> None:
    digest = candidate.bound["digest"]
    try:
        manifests, signed = seen.manifests(), seen.signed()
    except (KeyError, TypeError, ValueError) as error:
        raise RuntimeCandidatePromotionError(
            "candidate_observation_unreadable", str(error)
        ) from error
    if seen.digest() != digest or signed != {digest}:
        raise RuntimeCandidatePromotionError("candidate_binding_mismatch", "observed digest")
    if sorted(manifests) != sorted(candidate.bound["platforms"]):
        raise RuntimeCandidatePromotionError("candidate_binding_mismatch", "observed platforms")
    for receipt in receipts:
        for row in receipt.value["observed"]["platforms"]:
            if manifests[row["platform"]] != row["manifest_digest"]:
                raise RuntimeCandidatePromotionError(
                    "candidate_binding_mismatch", f"{receipt.kind} observed another manifest"
                )


def _check_source(candidate: Candidate, revision: str) -> None:
    """Look at main and the release tag again. The workflow has just fetched both."""
    head = subprocess.run(
        ["git", "-C", str(Path.cwd()), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if head.returncode or head.stdout.strip() != revision:
        raise RuntimeCandidatePromotionError("workflow_revision_mismatch")
    try:
        built = candidate.publication["workflow"]["source_ref"]
        outcome = check_source(candidate.bound["source_revision"], built, check_head=False)
    except HistoryUnavailable as error:
        raise RuntimeCandidatePromotionError("candidate_source_unknown", str(error)) from error
    if outcome:
        raise RuntimeCandidatePromotionError("candidate_source_not_on_main")


def _check_declared(candidate: Candidate, receipt: Acceptance) -> None:
    declared, value = candidate.declaration, receipt.value
    for stated, wanted, code in (
        (value["candidate"], declared["candidate"], "candidate_binding_mismatch"),
        (
            value["acceptance_run_id"],
            declared["acceptance_run_id"],
            "acceptance_run_mismatch",
        ),
        (
            value["fixture_set_digest"],
            declared["fixture_set"]["digest"],
            "fixture_set_mismatch",
        ),
        (value["target_runtime"], declared["target_runtime"], "target_runtime_mismatch"),
    ):
        if stated != wanted:
            raise RuntimeCandidatePromotionError(code, f"{receipt.kind} and the declaration")


def _workflow_run(revision: str) -> dict[str, Any]:
    run_id, attempt = os.environ.get("GITHUB_RUN_ID", ""), os.environ.get("GITHUB_RUN_ATTEMPT", "")
    if not re.fullmatch("[1-9][0-9]*", run_id) or not re.fullmatch("[1-9][0-9]*", attempt):
        raise RuntimeCandidatePromotionError("workflow_run_unknown")
    return {
        "profile": "github_oidc",
        "role": PROMOTION.name,
        "repository": PROMOTION.repository,
        "revision": revision,
        "source_ref": MAIN,
        "run_id": run_id,
        "run_attempt": int(attempt),
        # Stated here, proven by the certificate, compared by ``check`` after signing.
        "runner_environment": "github_hosted",
        "oidc_issuer": GITHUB_ISSUER,
        "workflow_file": PROMOTION.workflow,
        "workflow_identity": PROMOTION.workflow_identity,
        "trigger": "workflow_dispatch",
        "environment": PROMOTION.environment,
    }


def promote_runtime_candidate(
    *,
    candidate: str,
    approved: bytes,
    before: Observation,
    after: Observation,
    revision: str,
    trusted_root: bytes,
    now: datetime,
) -> bytes:
    """Check both acceptances and the candidate, and return the promotion to sign."""
    inputs = load(candidate)
    _check_source(inputs, revision)
    signed = {
        kind: read_acceptance(
            read_file(Path.cwd(), inputs.receipts / f"{name}.json"),
            read_file(Path.cwd(), inputs.receipts / f"{name}.sigstore.json"),
            kind,
            trusted_root,
        )
        for kind, name in SLOTS.items()
    }
    deployed, tested = signed["receipt_a"].receipt, signed["receipt_b"].receipt
    for receipt in (deployed, tested):
        _check_declared(inputs, receipt)
        _hold(acceptance_clock_issue(receipt, now))
    for seen in (before, after):
        _check_observation(seen, inputs, deployed, tested)
    publication = inputs.publication
    raw = _encode(
        {
            "schema_version": 2,
            "receipt_id": "CUSTOS-RUNTIME-CANDIDATE-PROMOTION-V2",
            "status": "PROMOTED_UNCHANGED",
            "issuer": _workflow_run(revision),
            "approval": parse_document(approved, approval(PROMOTION)),
            "candidate": inputs.bound,
            "inputs": {
                "publication": {
                    "receipt_id": publication["receipt_id"],
                    "sha256": inputs.bound["publication_receipt_sha256"],
                    "size_bytes": inputs.publication_size,
                },
                "crucible_acceptance": signed["receipt_a"].embedded(),
                "custos_runtime_acceptance": signed["receipt_b"].embedded(),
            },
            "invariants": {
                "manifest_digest_before": before.digest(),
                "manifest_digest_after": after.digest(),
                "exact_digest_unchanged": True,
                "image_rebuilt": False,
                "tag_repointed": False,
                "registry_mutated": False,
            },
            "promoted_at": now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "expires_at": min(deployed, tested, key=lambda row: row.expires_at).value["expires_at"],
            "artifact_runtime_ready": True,
            "system_production_ready": False,
        }
    )
    _hold(_read(raw).clock_issue(now))
    return raw


def _encode(document: dict[str, Any]) -> bytes:
    return (json.dumps(document, indent=2, sort_keys=True) + "\n").encode()


def _read(raw: bytes) -> Promotion:
    if len(raw) > MAX_PROMOTION_BYTES:
        raise RuntimeCandidatePromotionError("promotion_too_large")
    return parse_promotion(raw)


def check_signed_promotion(
    raw: bytes, bundle: bytes, trusted_root: bytes, now: datetime
) -> Promotion:
    """Verify all three signatures and every rule that does not need the registry."""
    try:
        signer = signer_of(raw, bundle, trusted_root)
    except SignatureRefused as error:
        raise RuntimeCandidatePromotionError("promotion_signature_invalid", str(error)) from error
    promotion = _read(raw)
    _hold(issuer_issue(promotion.value["issuer"], signer, "promotion_identity_mismatch"))
    read_acceptance(promotion.deployed_raw, promotion.deployed_bundle, "receipt_a", trusted_root)
    read_acceptance(promotion.tested_raw, promotion.tested_bundle, "receipt_b", trusted_root)
    _hold(promotion.clock_issue(now))
    return promotion


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    write = commands.add_parser("write", help="write the unsigned promotion")
    write.add_argument("--candidate", required=True, help="64 hexadecimal digits")
    write.add_argument("--approval", type=Path, required=True)
    for when in ("before", "after"):
        write.add_argument(f"--index-{when}", type=Path, required=True)
        write.add_argument(f"--signature-{when}", type=Path, required=True)
    write.add_argument("--output", type=Path, required=True)
    check = commands.add_parser("check", help="read a signed promotion as a runner would")
    check.add_argument("--promotion", type=Path, required=True)
    check.add_argument("--bundle", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    now = datetime.now(UTC).replace(microsecond=0)
    try:
        root = production_trusted_root()
        if args.command == "check":
            raw = args.promotion.read_bytes()
            check_signed_promotion(raw, args.bundle.read_bytes(), root, now)
        else:
            raw = promote_runtime_candidate(
                candidate=args.candidate,
                approved=args.approval.read_bytes(),
                before=Observation(
                    args.index_before.read_bytes(), args.signature_before.read_bytes()
                ),
                after=Observation(args.index_after.read_bytes(), args.signature_after.read_bytes()),
                revision=os.environ.get("GITHUB_SHA", ""),
                trusted_root=root,
                now=now,
            )
            with args.output.open("xb") as stream:
                stream.write(raw)
    except (RuntimeCandidatePromotionError, InputError, SignatureRefused, OSError) as error:
        print(f"runtime candidate promotion refused: {error}", file=sys.stderr)
        return 2
    print(f"promotion_sha256={hashlib.sha256(raw).hexdigest()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
