"""Exercise the review-only registration command against isolated Git and API fixtures."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import zipfile
from pathlib import Path

import pytest

from scripts import toolkit_registration as reg

ROOT = Path(__file__).resolve().parents[1]


def git(root: Path, *args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=root, input=data, check=True, capture_output=True
    ).stdout


def canonical(doc: object) -> bytes:
    return (json.dumps(doc, sort_keys=True, indent=2) + "\n").encode()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Promotion:
    def __init__(self, root: Path) -> None:
        self.root = root
        git(root, "init", "-q", "-b", "main")
        self.old = json.loads((ROOT / reg.ECOSYSTEM).read_bytes())["toolkit_rc_release"]
        prior = self.old["receipt_path"]
        self.files = [
            reg.ECOSYSTEM,
            reg.GATE,
            reg.MANIFEST,
            prior,
            prior + ".sha256",
            reg.RELEASE,
            reg.PROMOTE,
            "scripts/toolkit_rc_promote.py",
            "scripts/check-toolkit-release-pin.py",
        ]
        for name in self.files:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes((ROOT / name).read_bytes())
        # Keep both revisions local even in a shallow checkout of the test suite.
        self.commit([reg.RELEASE, reg.PROMOTE])
        base = git(root, "rev-parse", "HEAD").decode().strip()
        self.initial = (root / prior).read_text().replace(self.old["source_commit"], base).encode()
        (root / prior).write_bytes(self.initial)
        (root / (prior + ".sha256")).write_text(f"{digest(self.initial)}  {Path(prior).name}\n")
        for path in (root / reg.GATE, root / reg.ECOSYSTEM):
            path.write_text(
                path.read_text()
                .replace(self.old["source_commit"], base)
                .replace(self.old["receipt_sha256"], digest(self.initial))
            )
        self.commit(self.files)
        sha = git(root, "rev-parse", "HEAD").decode().strip()
        number = int(self.old["candidate_version"].split("rc")[1]) + 1
        self.version = f"0.1.0rc{number}"
        self.path = f"docs/authority/receipts/custos-toolkit-rc{number}-authority-v1.json"
        self.release_id = self.old["release_run_id"] + 1000
        self.run_id = self.old["promotion_run_id"] + 1000
        self.receipt = json.loads(
            (ROOT / prior)
            .read_text()
            .replace(self.old["candidate_version"], self.version)
            .replace(self.old["source_commit"], sha)
            .replace(self.old["manifest_digest"][7:], "c" * 64)
        )
        pub = self.receipt["publication_receipt"]
        pub["workflow_run_id"] = self.release_id
        manifest = canonical(self.receipt["toolkit_manifest"])
        self.receipt["toolkit_manifest_sha256"] = digest(manifest)
        for layer in pub["layers"]:
            if layer["role"] == "release_manifest":
                layer.update(digest="sha256:" + digest(manifest), size_bytes=len(manifest))
        common = {
            "event": "workflow_dispatch",
            "head_branch": "main",
            "head_sha": sha,
            "repository": {"full_name": reg.REPO},
            "head_repository": {"full_name": reg.REPO},
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
        }
        self.release = dict(common, id=self.release_id, path=reg.RELEASE)
        self.promotion = dict(common, id=self.run_id, path=reg.PROMOTE)
        self.artifact = {
            "name": f"toolkit-rc-authority-{self.version}-1",
            "id": 71,
            "expired": False,
            "workflow_run": {"id": self.run_id, "head_sha": sha},
        }
        policy = self.old["release_environment_policy"]
        self.approvals = [
            {
                "state": "approved",
                "user": {"login": policy["required_reviewer"]},
                "environments": [{"id": policy["environment_id"], "name": "toolkit-rc-release"}],
            }
        ]
        self.pack()

    def commit(self, paths: list[str]) -> None:
        git(self.root, "add", "--", *paths)
        git(
            self.root,
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "user.name=Test",
            "commit",
            "-qm",
            "test: fixture",
            "--",
            *paths,
        )

    def pack(self, *, extra: bool = False, bad_checksum: bool = False) -> None:
        content = canonical(self.receipt)
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(reg.FILE, content)
            checksum = "0" * 64 if bad_checksum else digest(content)
            archive.writestr(reg.FILE + ".sha256", f"{checksum}  {reg.FILE}\n")
            if extra:
                archive.writestr("../not-an-input", "ignore")
        self.archive = data.getvalue()
        self.artifact.update(
            digest="sha256:" + digest(self.archive), size_in_bytes=len(self.archive)
        )

    def get(self, path: str) -> bytes:
        if path == "actions/artifacts/71/zip":
            return self.archive
        return canonical(
            {
                f"actions/runs/{self.run_id}": self.promotion,
                f"actions/runs/{self.run_id}/artifacts?per_page=100": {
                    "artifacts": [self.artifact],
                    "total_count": 1,
                },
                f"actions/runs/{self.release_id}": self.release,
                f"actions/runs/{self.release_id}/approvals": self.approvals,
            }[path]
        )


@pytest.fixture
def case(tmp_path: Path) -> Promotion:
    return Promotion(tmp_path)


def test_review_patch_changes_only_the_registration_and_preserves_history(case: Promotion) -> None:
    patch = reg.preview(case.root, case.run_id, case.get)
    assert not git(case.root, "status", "--porcelain")
    git(case.root, "apply", "--check", "-", data=patch)
    git(case.root, "apply", "-", data=patch)
    new_files = [case.path, case.path + ".sha256"]
    assert (case.root / case.path).read_bytes() == canonical(case.receipt)
    changes = [reg.ECOSYSTEM, reg.GATE, reg.MANIFEST, *new_files]
    case.commit(changes)
    assert set(git(case.root, "diff", "--name-only", "HEAD^", "HEAD").decode().splitlines()) == set(
        changes
    )
    assert reg.release_dist._load_pin_check().check(case.root)["toolkit_matches_rc"]
    release = json.loads((case.root / reg.ECOSYSTEM).read_bytes())["toolkit_rc_release"]
    assert release["promotion_artifact_digest"] == case.artifact["digest"]
    assert release["open_blockers"] == case.old["open_blockers"]
    assert release["runtime_ready"] is release["production_ready"] is False
    assert case.version in (case.root / reg.GATE).read_text()
    assert (case.root / case.old["receipt_path"]).read_bytes() == case.initial
    with pytest.raises(ValueError):
        reg.preview(case.root, case.run_id, case.get)


@pytest.mark.parametrize(
    ("which", "field", "value"),
    [
        ("promotion", "id", 1),
        ("promotion", "path", "other"),
        ("promotion", "event", "push"),
        ("promotion", "head_branch", "feature"),
        ("promotion", "head_repository", {"full_name": "someone/else"}),
        ("promotion", "conclusion", "failure"),
        ("promotion", "run_attempt", 2),
        ("release", "status", "queued"),
        ("release", "repository", {"full_name": "elsewhere"}),
        ("release", "head_sha", "a" * 40),
        ("release", "path", reg.PROMOTE),
        ("release", "run_attempt", True),
        ("artifact", "expired", True),
        ("artifact", "name", "toolkit-rc-authority-0.1.0rc1-1"),
        ("artifact", "digest", "sha256:" + "0" * 64),
        ("artifact", "size_in_bytes", 0),
        ("artifact", "workflow_run", {"id": 1}),
        ("artifact", "id", False),
    ],
)
def test_refuses_wrong_run_or_archive_identity(
    case: Promotion, which: str, field: str, value: object
) -> None:
    getattr(case, which)[field] = value
    with pytest.raises(ValueError):
        reg.preview(case.root, case.run_id, case.get)


@pytest.mark.parametrize(
    "problem",
    [
        "approval",
        "environment",
        "checksum",
        "extra",
        "manifest",
        "wheel",
        "pending",
        "dirty",
        "occupied",
        "source",
        "verifier",
    ],
)
def test_no_patch_on_incomplete_evidence(case: Promotion, problem: str) -> None:
    if problem == "approval":
        case.approvals[0]["state"] = "rejected"
    elif problem == "environment":
        case.approvals[0]["environments"][0]["id"] = 1
    elif problem == "checksum":
        case.pack(bad_checksum=True)
    elif problem == "extra":
        case.pack(extra=True)
    elif problem == "manifest":
        case.receipt["toolkit_manifest_sha256"] = "0" * 64
        case.pack()
    elif problem == "wheel":
        next(
            row
            for row in case.receipt["publication_receipt"]["layers"]
            if row["role"] == "nautilus_wheel.wheel"
        )["digest"] = "sha256:" + "f" * 64
        case.pack()
    elif problem == "pending":
        case.receipt["ready"] = False
        case.pack()
    elif problem == "dirty":
        (case.root / reg.GATE).write_text("uncommitted")
    elif problem == "occupied":
        (case.root / case.path).write_bytes(b"never overwrite")
        case.commit([case.path])
    else:
        file = "packages/custos-strategy-toolkit/src/new.py" if problem == "source" else reg.PROMOTE
        (case.root / file).parent.mkdir(parents=True, exist_ok=True)
        (case.root / file).write_text("changed")
        case.commit([file])
    with pytest.raises(ValueError):
        reg.preview(case.root, case.run_id, case.get)


@pytest.mark.parametrize(
    "problem",
    [
        "local_toolkit",
        "promotion_code",
        "sidecar",
        "repeat_host",
        "rerun",
        "new_head",
        "approval_conflict",
        "previous_run",
    ],
)
def test_refuses_stale_or_ambiguous_review_inputs(case: Promotion, problem: str) -> None:
    original = case.get
    if problem == "local_toolkit":
        path = case.root / "packages/custos-strategy-toolkit/src/not_committed.py"
        path.parent.mkdir(parents=True)
        path.write_text("changed")
    elif problem == "promotion_code":
        path = "scripts/toolkit_rc_promote.py"
        (case.root / path).write_text("changed")
        case.commit([path])
    elif problem == "sidecar":
        (case.root / (case.old["receipt_path"] + ".sha256")).write_text("changed")
    elif problem == "approval_conflict":
        case.approvals.append({**case.approvals[0], "state": "rejected"})
    elif problem == "previous_run":
        case.receipt["publication_receipt"]["workflow_run_id"] = case.run_id
        case.pack()
    queried = 0

    def get(path: str) -> bytes:
        nonlocal queried
        if problem == "repeat_host" and "/artifacts?" in path:
            return canonical({"artifacts": [case.artifact, case.artifact], "total_count": 2})
        if problem == "rerun" and path == f"actions/runs/{case.run_id}":
            queried += 1
            if queried > 1:
                return canonical(dict(case.promotion, run_attempt=2))
        if problem == "new_head" and path.endswith("/approvals"):
            (case.root / "unrelated").write_text("later")
            case.commit(["unrelated"])
        return original(path)

    with pytest.raises(ValueError):
        reg.preview(case.root, case.run_id, get)


def test_command_reads_only_pinned_repository_and_outputs_an_applicable_patch(
    case: Promotion,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import sys

    real_run = subprocess.run

    def dispatch(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if args[0] != "gh":
            return real_run(args, **kwargs)
        assert args[:-1] == ["gh", "api", "--hostname", "github.com", "--method", "GET"]
        prefix = "repos/the-alephain-guild/custos/"
        assert args[-1].startswith(prefix)
        return subprocess.CompletedProcess(args, 0, case.get(args[-1][len(prefix) :]))

    monkeypatch.setattr(subprocess, "run", dispatch)
    monkeypatch.setattr(reg.release_dist, "ROOT", case.root)
    monkeypatch.setattr(sys, "argv", ["toolkit_registration", "--promotion-run", str(case.run_id)])
    assert reg.main() == 0
    output = capsys.readouterr()
    git(case.root, "apply", "--check", "-", data=output.out.encode())
    assert output.err == ""
    assert git(case.root, "status", "--porcelain") == b""
    case.approvals[0]["state"] = "rejected"
    assert reg.main() == 1
    denied = capsys.readouterr()
    assert not denied.out and "approval" in denied.err
