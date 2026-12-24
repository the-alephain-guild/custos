#!/usr/bin/env python3
"""Write, check and publish the signed list of revoked runtime admissions.

The entries come from one file on main and from nowhere else. ``write`` adds who changed
that file last, the number of this run and a validity of 72 hours. ``check`` reads a signed
list as a runner has to. ``publish`` puts a checked list into the registry.

Readers refuse a list with a lower number than one they have seen. The number is the run
number of the workflow, so the workflow file must never be renamed: GitHub would start
again at 1, and every reader would refuse all lists from then on.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from custos.contracts.runtime_admission_inputs import (
    InputError,
    RevocationList,
    closed,
    parse_document,
    parse_revocation_list,
    revocation_schema,
)
from custos.contracts.runtime_candidate_receipts import (
    CUSTOS,
    GITHUB_ISSUER,
    MAIN,
    CertificateSigner,
)
from scripts.runtime_acceptance_approval import (
    ApprovalRefused,
    Fetch,
    commits_on_main,
    git,
    github,
)
from scripts.runtime_signature import SignatureRefused, production_trusted_root, signer_of
from scripts.toolkit_rc_oci import (
    OCI_MANIFEST_MEDIA_TYPE,
    OCI_TITLE_ANNOTATION,
    OciDescriptor,
    OciRegistryClient,
    OciRegistryError,
    canonical_json,
    sha256_digest,
)

ENTRIES = Path("docs/authority/runtime-admission/revocations.json")
ENTRIES_SCHEMA = closed(
    schema_version={"const": 1}, entries=revocation_schema()["properties"]["entries"]
)
WORKFLOW = ".github/workflows/revoke-runtime-admission.yml"
IDENTITY = f"https://github.com/{CUSTOS}/{WORKFLOW}@{MAIN}"
TRIGGERS = ("workflow_dispatch", "schedule")
VALIDITY = timedelta(hours=72)
REGISTRY = "ghcr.io"
REPOSITORY = f"{CUSTOS}-runtime-revocations"
ARTIFACT_TYPE = "application/vnd.alephain.custos.runtime-revocations.v1"
LIST_NAME = "runtime-revocations.json"
BUNDLE_NAME = "runtime-revocations.sigstore.json"
CURRENT = "current"
EMPTY_TYPE = "application/vnd.oci.empty.v1+json"
EMPTY = b"{}"


class RevocationRefused(ValueError):
    """The list may not be signed or published. The code says why."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


def _account(fetch: Fetch, commit: str) -> str:
    """The GitHub account behind a commit. A merge belongs to who merged it."""
    answer = fetch(f"commits/{commit}")
    for role in ("author", "committer"):
        login = (answer.get(role) or {}).get("login")
        if isinstance(login, str) and login:
            return login
    raise RevocationRefused("entries_author_unknown", commit)


def write_list(*, environment: dict[str, str], now: datetime, fetch: Fetch) -> bytes:
    """The unsigned list for this run, from the entries that main holds right now."""
    number, attempt = environment["GITHUB_RUN_NUMBER"], environment["GITHUB_RUN_ATTEMPT"]
    if not re.fullmatch("[1-9][0-9]*", number):
        raise RevocationRefused("run_number_unknown")
    if attempt != "1":
        # A repeated run keeps its number and its commit, and so its old entries.
        raise RevocationRefused("run_repeated", "start a new run instead")
    if environment["GITHUB_SHA"] != git("rev-parse", "HEAD").strip():
        raise RevocationRefused("workflow_revision_mismatch")
    raw = (Path.cwd() / ENTRIES).read_bytes()
    if raw != git("show", f"refs/remotes/origin/main:{ENTRIES}").encode():
        raise RevocationRefused("entries_changed_on_main", "start a new run instead")
    entries = parse_document(raw, ENTRIES_SCHEMA)["entries"]
    commit = commits_on_main(ENTRIES)[-1]
    issued = now.astimezone(UTC).replace(microsecond=0)
    value = {
        "schema_version": 1,
        "entries_commit": commit,
        "entries_author": _account(fetch, commit),
        "triggering_actor": environment["GITHUB_TRIGGERING_ACTOR"],
        "sequence": int(number),
        "issued_at": issued.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expires_at": (issued + VALIDITY).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "entries": entries,
    }
    document = (json.dumps(value, indent=2) + "\n").encode()
    parse_revocation_list(document)
    return document


def may_revoke(signer: CertificateSigner) -> bool:
    """The list names no signer, so the only one that may sign it is named here."""
    return signer.trigger in TRIGGERS and signer == CertificateSigner(
        issuer=GITHUB_ISSUER,
        identity=IDENTITY,
        repository=CUSTOS,
        revision=signer.revision,
        source_ref=MAIN,
        trigger=signer.trigger,
        runner_environment="github-hosted",
    )


def check_list(raw: bytes, bundle: bytes, trusted_root: bytes, now: datetime) -> RevocationList:
    try:
        signer = signer_of(raw, bundle, trusted_root)
    except SignatureRefused as error:
        raise RevocationRefused("revocation_signature_invalid", str(error)) from error
    if not may_revoke(signer):
        raise RevocationRefused("revocation_identity_mismatch")
    parsed = parse_revocation_list(raw)
    if issue := parsed.current_issue(now=now, high_water=0):
        raise RevocationRefused(issue)
    return parsed


def _descriptor(name: str | None, media_type: str, content: bytes) -> OciDescriptor:
    annotations = {OCI_TITLE_ANNOTATION: name} if name else {}
    return OciDescriptor(media_type, sha256_digest(content), len(content), annotations)


def _published_sequence(client: OciRegistryClient) -> int:
    """The number of the list that the moving tag names now, or 0 before the first one."""
    if client.resolve_manifest(CURRENT) is None:
        return 0
    manifest, _ = client.read_manifest(CURRENT)
    layers = json.loads(manifest)["layers"]
    (found,) = [row for row in layers if row["annotations"][OCI_TITLE_ANNOTATION] == LIST_NAME]
    return parse_revocation_list(client.read_blob(found["digest"])).sequence


def publish(client: OciRegistryClient, raw: bytes, bundle: bytes, sequence: int) -> str:
    """Push both files as one artifact and return its digest.

    The numbered tag is written once. The moving tag only tells a host where to look: the
    host pulls by digest and trusts the signature and the number, not the tag.
    """
    numbered = f"sequence-{sequence}"
    try:
        published = _published_sequence(client)
    except (KeyError, TypeError, ValueError) as error:
        raise RevocationRefused("published_list_unreadable", str(error)) from error
    if published >= sequence or client.resolve_manifest(numbered) is not None:
        raise RevocationRefused("sequence_already_published", str(max(published, sequence)))
    config = _descriptor(None, EMPTY_TYPE, EMPTY)
    contents = ((LIST_NAME, raw), (BUNDLE_NAME, bundle))
    layers = [_descriptor(name, "application/json", content) for name, content in contents]
    manifest = canonical_json(
        {
            "schemaVersion": 2,
            "mediaType": OCI_MANIFEST_MEDIA_TYPE,
            "artifactType": ARTIFACT_TYPE,
            "config": config.document(),
            "layers": [layer.document() for layer in layers],
            "annotations": {
                "org.opencontainers.image.source": f"https://github.com/{CUSTOS}",
            },
        }
    )
    blobs = (EMPTY, raw, bundle)
    for descriptor, content in zip((config, *layers), blobs, strict=True):
        client.upload_blob(descriptor, content)
    digest = sha256_digest(manifest)
    for tag in (numbered, CURRENT):
        client.put_manifest(tag, manifest)
        client.verify_release(
            tag=tag,
            manifest_digest=digest,
            manifest_content=manifest,
            descriptors=(config, *layers),
        )
    return digest


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    write = commands.add_parser("write", help="write the unsigned list for this run")
    write.add_argument("--output", type=Path, required=True)
    for name, text in (
        ("check", "read a signed list as a runner would"),
        ("publish", "check a signed list, then push it"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("--list", type=Path, required=True)
        command.add_argument("--bundle", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    now = datetime.now(UTC)
    try:
        if args.command == "write":
            token = os.environ["GITHUB_TOKEN"]
            raw = write_list(environment=dict(os.environ), now=now, fetch=github(token))
            with args.output.open("xb") as stream:
                stream.write(raw)
        else:
            raw, bundle = args.list.read_bytes(), args.bundle.read_bytes()
            parsed = check_list(raw, bundle, production_trusted_root(), now)
            if args.command == "publish":
                client = OciRegistryClient(
                    REGISTRY,
                    REPOSITORY,
                    username=os.environ["GITHUB_ACTOR"],
                    token=os.environ["GITHUB_TOKEN"],
                )
                digest = publish(client, raw, bundle, parsed.sequence)
                print(f"reference={REGISTRY}/{REPOSITORY}@{digest}")
    except KeyError as error:
        print(f"revocation list refused: {error} is not set", file=sys.stderr)
        return 2
    except (
        RevocationRefused,
        InputError,
        ApprovalRefused,
        SignatureRefused,
        OciRegistryError,
        OSError,
    ) as error:
        print(f"revocation list refused: {error}", file=sys.stderr)
        return 2
    print(f"list_sha256={hashlib.sha256(raw).hexdigest()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
