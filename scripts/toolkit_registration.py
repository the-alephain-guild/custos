"""Prepare a review-only diff from a successful protected toolkit promotion.

Run from a clean, full checkout with read-only GitHub CLI access:
    uv run --frozen python -m scripts.toolkit_registration --promotion-run RUN_ID > proposed.patch

The patch must be reviewed separately. This command never signs, publishes,
installs, changes repository settings or writes to the checkout.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import io
import json
import re
import subprocess
import sys
import tomllib
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from custos_toolkit.contracts import ToolkitRcAuthorityReadyReceiptV1

from scripts import check_release_version as notes
from scripts import release_dist
from scripts.toolkit_rc_promote import require_production_publication_receipt

REPO = "the-alephain-guild/custos"
PROMOTE = ".github/workflows/promote-toolkit-rc.yml"
RELEASE = ".github/workflows/release-toolkit-rc.yml"
FILE = "custos-toolkit-rc-ready-candidate-v1.json"
ECOSYSTEM = "docs/authority/ecosystem-authority.json"
GATE = "scripts/check-authority-docs.py"
MANIFEST = "authority-manifest.json"
MAX_BYTES = 1024 * 1024
Get = Callable[[str], bytes]


class RegistrationError(ValueError):
    """A refusal safe to show without disclosing any remote response."""


def _github(path: str) -> bytes:
    return subprocess.run(
        ["gh", "api", "--hostname", "github.com", "--method", "GET", f"repos/{REPO}/{path}"],
        check=True,
        capture_output=True,
        timeout=60,
    ).stdout


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True).stdout


def _id(value: object) -> int:
    if type(value) is not int or value <= 0:
        raise RegistrationError("expected a positive integer identifier")
    return value


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _canonical(document: object) -> bytes:
    return (json.dumps(document, sort_keys=True, indent=2) + "\n").encode()


def _run(get: Get, run_id: int, workflow: str) -> dict[str, Any]:
    run = json.loads(get(f"actions/runs/{_id(run_id)}"))
    if (
        _id(run["id"]) != run_id
        or run["path"] != workflow
        or run["event"] != "workflow_dispatch"
        or run["repository"]["full_name"] != REPO
        or run["head_repository"]["full_name"] != REPO
        or run["head_branch"] != "main"
        or run["status"] != "completed"
        or run["conclusion"] != "success"
        or not re.fullmatch("[0-9a-f]{40}", run["head_sha"])
    ):
        raise RegistrationError(
            "expected a successful main-branch workflow in the release repository"
        )
    _id(run["run_attempt"])
    return run


def _candidate(get: Get, run: dict[str, Any]) -> tuple[bytes, str, str]:
    listing = json.loads(get(f"actions/runs/{run['id']}/artifacts?per_page=100"))
    items = listing["artifacts"]
    if _id(listing["total_count"]) != len(items):
        raise RegistrationError("incomplete promotion artifact list")
    pattern = re.compile(r"toolkit-rc-authority-(0\.1\.0rc[1-9][0-9]*)-" + str(run["run_attempt"]))
    matches = [(item, m[1]) for item in items if (m := pattern.fullmatch(item["name"]))]
    if len(matches) != 1:
        raise RegistrationError("expected exactly one artifact from this promotion attempt")
    item, version = matches[0]
    if (
        item["expired"] is not False
        or _id(item["workflow_run"]["id"]) != run["id"]
        or item["workflow_run"]["head_sha"] != run["head_sha"]
        or _id(item["size_in_bytes"]) > MAX_BYTES
    ):
        raise RegistrationError("expired or mismatched promotion artifact")
    blob = get(f"actions/artifacts/{_id(item['id'])}/zip")
    digest = "sha256:" + _digest(blob)
    if item["digest"] != digest or len(blob) != item["size_in_bytes"]:
        raise RegistrationError("promotion archive differs from the workflow artifact")
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        if sorted(archive.namelist()) != [FILE, FILE + ".sha256"] or any(
            info.file_size > MAX_BYTES for info in archive.infolist()
        ):
            raise RegistrationError("unexpected promotion archive contents")
        raw = archive.read(FILE)
        if archive.read(FILE + ".sha256") != f"{_digest(raw)}  {FILE}\n".encode():
            raise RegistrationError("candidate checksum differs")
    return raw, version, digest


def _approved(get: Get, run_id: int, policy: dict[str, Any]) -> None:
    reviews = json.loads(get(f"actions/runs/{run_id}/approvals"))
    decisions = [
        review
        for review in reviews
        if any(
            item["name"] == "toolkit-rc-release" and item["id"] == policy["environment_id"]
            for item in review["environments"]
        )
    ]
    if not decisions or any(
        row["state"] != "approved" or row["user"]["login"] != policy["required_reviewer"]
        for row in decisions
    ):
        raise RegistrationError("missing or conflicting protected release approval")


def _receipt(raw: bytes, version: str) -> ToolkitRcAuthorityReadyReceiptV1:
    ready = ToolkitRcAuthorityReadyReceiptV1.model_validate_json(raw)
    pub = ready.publication_receipt
    require_production_publication_receipt(pub)
    if (
        raw != _canonical(ready.model_dump(mode="json"))
        or ready.candidate_version != version
        or pub.registry != "ghcr.io"
        or pub.repository != "the-alephain-guild/custos-strategy-toolkit"
        or pub.release_environment != "toolkit-rc-release"
    ):
        raise RegistrationError("candidate differs from protected promotion output")
    manifest = _canonical(ready.toolkit_manifest.model_dump(mode="json"))
    layers = {item.role: item for item in pub.layers}
    if (
        len(layers) != len(pub.layers)
        or _digest(manifest) != ready.toolkit_manifest_sha256
        or layers["release_manifest"].digest != "sha256:" + ready.toolkit_manifest_sha256
        or layers["release_manifest"].size_bytes != len(manifest)
        or layers["build_manifest"].digest != "sha256:" + ready.build_manifest_sha256
    ):
        raise RegistrationError("release manifest differs from the published layers")
    for member in ready.toolkit_manifest.members:
        layer = layers[f"{member.role}.wheel"]
        if (
            layer.source_coordinate != member.wheel.coordinate
            or layer.digest != "sha256:" + member.wheel.sha256
            or layer.size_bytes != member.wheel.size_bytes
            or layer.title != member.wheel.coordinate.rsplit("/", 1)[-1].split("@", 1)[0]
        ):
            raise RegistrationError("published wheel differs from the toolkit manifest")
    return ready


def _read(root: Path, name: str) -> bytes:
    path = root / name
    committed = _git(root, "cat-file", "blob", "HEAD:" + name)
    if path.resolve() != path or path.read_bytes() != committed:
        raise RegistrationError("release inputs must match the checked-out commit")
    return committed


def _diff(name: str, old: bytes, new: bytes) -> bytes:
    return b"".join(
        difflib.diff_bytes(
            difflib.unified_diff,
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            b"a/" + name.encode() if old else b"/dev/null",
            b"b/" + name.encode(),
        )
    )


def _notes_patch(root: Path, previous: str, candidate: str) -> bytes:
    # A toolkit promotion can precede the next runner version bump. Never rewrite
    # a published release to advertise a toolkit it did not ship.
    version = tomllib.loads(_read(root, "pyproject.toml").decode())["project"]["version"]
    before = _read(root, "CHANGELOG.md")
    text = before.decode()
    entry = notes.release_entry(text, version)
    if entry.splitlines()[0] != f"## [{version}] - Unreleased":
        return b""
    adapter = _read(root, notes.ADAPTER).decode()
    line = notes.dependency_line(entry)
    if line not in (notes.PENDING, notes.dependency_note(adapter, previous)):
        raise RegistrationError("unexpected existing toolkit dependency in the release notes")
    replacement = notes.dependency_note(adapter, candidate)
    revised = re.sub(
        rf"^{re.escape(line)}(?=\r?$)", lambda _: replacement, entry, flags=re.MULTILINE
    )
    return _diff("CHANGELOG.md", before, text.replace(entry, revised, 1).encode())


def _patch(root: Path, old: dict[str, Any], updated: dict[str, Any], raw: bytes) -> bytes:
    name = updated["receipt_path"]
    result = [_notes_patch(root, old["candidate_version"], updated["candidate_version"])]
    for path in (MANIFEST, ECOSYSTEM, GATE):
        before = _read(root, path)
        after = before
        for field, value in updated.items():
            if path == MANIFEST and field != "receipt_path":
                continue
            # Replace only the reviewed literal set. A changed layout needs review.
            count = 4 if field == "receipt_path" and path != ECOSYSTEM else 1
            if field == "manifest_digest" and path == ECOSYSTEM:
                count = 2
            prior = str(old[field]).encode("ascii")
            if not prior or before.count(prior) != count or after.count(prior) != count:
                raise RegistrationError(f"unexpected {field} pin count in {path}")
            after = after.replace(prior, str(value).encode("ascii"))
        result.append(_diff(path, before, after))
    for path, content in (
        (name, raw),
        (name + ".sha256", f"{_digest(raw)}  {Path(name).name}\n".encode()),
    ):
        target = root / path
        if target.resolve() != target or target.exists() or target.is_symlink():
            raise RegistrationError("cannot overwrite an existing receipt")
        result.append(_diff(path, b"", content))
    return b"".join(result)


def preview(root: Path, run_id: int, get: Get) -> bytes:
    """Fetch only the selected promotion and its linked release, then emit one diff."""
    root = root.resolve()
    head = _git(root, "rev-parse", "HEAD")
    pin = release_dist._load_pin_check()
    current = pin.check(root)
    old = json.loads(_read(root, ECOSYSTEM))["toolkit_rc_release"]
    prior = current["receipt_path"]
    if _read(root, prior + ".sha256") != (
        f"{current['receipt_sha256']}  {Path(prior).name}\n".encode()
    ):
        raise RegistrationError("current receipt checksum is inconsistent")
    if _git(
        root,
        "--no-optional-locks",
        "status",
        "--porcelain",
        "--untracked-files=all",
        "--",
        *pin.TOOLKIT_DIRECTORIES,
        MANIFEST,
        "CHANGELOG.md",
        "pyproject.toml",
        GATE,
        ECOSYSTEM,
        RELEASE,
        PROMOTE,
        "scripts/toolkit_rc_promote.py",
        "docs/authority/receipts",
    ):
        raise RegistrationError("use a clean checkout of the release inputs")
    promotion = _run(get, run_id, PROMOTE)
    raw, version, archive_digest = _candidate(get, promotion)
    if int(version.split("rc")[1]) <= int(current["candidate_version"].split("rc")[1]):
        raise RegistrationError("candidate does not advance the registered version")
    ready = _receipt(raw, version)
    pub = ready.publication_receipt
    release_id = _id(pub.workflow_run_id)
    if release_id == run_id:
        raise RegistrationError("the release and independent verification must be separate")
    release = _run(get, release_id, RELEASE)
    if (
        release["head_sha"] != ready.source_commit
        or release["run_attempt"] != pub.workflow_run_attempt
    ):
        raise RegistrationError("release source or attempt differs from publication")
    _approved(get, release_id, old["release_environment_policy"])
    verifier = promotion["head_sha"]
    if pin.differing_files(root, ready.source_commit):
        raise RegistrationError("toolkit changed after the published source")
    _git(root, "merge-base", "--is-ancestor", ready.source_commit, verifier)
    _git(root, "merge-base", "--is-ancestor", verifier, "HEAD")
    for commit, path in [
        (verifier, PROMOTE),
        (verifier, "scripts/toolkit_rc_promote.py"),
        (ready.source_commit, RELEASE),
    ]:
        if _read(root, path) != _git(root, "cat-file", "blob", commit + ":" + path):
            raise RegistrationError("workflow or verifier differs from the reviewed checkout")
    patch = _patch(
        root,
        old,
        {
            "receipt_path": f"docs/authority/receipts/custos-toolkit-rc{version.split('rc')[1]}-authority-v1.json",
            "receipt_sha256": _digest(raw),
            "candidate_version": version,
            "source_commit": ready.source_commit,
            "manifest_digest": pub.manifest_digest,
            "release_run_id": release_id,
            "promotion_run_id": run_id,
            "promotion_artifact_digest": archive_digest,
        },
        raw,
    )
    # A rerun can supersede an attempt while the artifact is being read.
    for run, workflow in ((release, RELEASE), (promotion, PROMOTE)):
        latest = _run(get, run["id"], workflow)
        if (latest["head_sha"], latest["run_attempt"]) != (run["head_sha"], run["run_attempt"]):
            raise RegistrationError("workflow changed during verification")
    subprocess.run(
        ["git", "apply", "--check", "-"], cwd=root, input=patch, capture_output=True, check=True
    )
    if _git(root, "rev-parse", "HEAD") != head:
        raise RegistrationError("checkout changed during verification")
    return patch


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--promotion-run", type=int, required=True)
    args = parser.parse_args()
    try:
        patch = preview(release_dist.ROOT, args.promotion_run, _github)
    except RegistrationError as error:
        print(f"Toolkit registration refused: {error}", file=sys.stderr)
        return 1
    except (
        KeyError,
        TypeError,
        ValueError,
        RuntimeError,
        OSError,
        subprocess.SubprocessError,
        zipfile.BadZipFile,
    ):
        print(
            "Toolkit registration refused. Check protected runs, approval, archive and checkout.",
            file=sys.stderr,
        )
        return 1
    sys.stdout.buffer.write(patch)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
