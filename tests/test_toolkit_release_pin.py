"""A runner release is refused while the toolkit differs from the authorized rc."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check-toolkit-release-pin.py"
RECEIPT = "docs/authority/receipts/custos-toolkit-rc99-authority-v1.json"
MANIFEST_DIGEST = "sha256:" + "a" * 64


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_toolkit_release_pin", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pin = _load()


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
            "LC_ALL": "C",
        },
    ).stdout.strip()


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _repository(tmp_path: Path, *, receipt_digest_ok: bool = True) -> tuple[Path, str]:
    """A repository whose first commit is the rc source and registers that rc."""

    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _write(root, "packages/custos-strategy-toolkit/src/base.py", "BASE = 1\n")
    _write(root, "packages/custos-strategy-toolkit-nautilus/src/adapter.py", "ADAPTER = 1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "rc source")
    source = _git(root, "rev-parse", "HEAD")
    receipt = {
        "candidate_version": "0.1.0rc99",
        "source_commit": source,
        "status": "READY_TOOLKIT_RC",
        "ready": True,
        "handoff_ready": True,
        "authority_registered": True,
        "remote_publication_verified": True,
        "production_signature_verified": True,
        "production_credentials_used": True,
        "final_blockers": [],
        "publication_receipt": {
            "manifest_digest": MANIFEST_DIGEST,
            "source_commit": source,
            "candidate_version": "0.1.0rc99",
            "workflow_run_id": 456,
            "release_environment": "toolkit-rc-release",
            "tag_readback_verified": True,
            "manifest_commit_verified": True,
            "descriptor_readback_verified": True,
        },
    }
    _write(root, RECEIPT, json.dumps(receipt) + "\n")
    digest = hashlib.sha256((root / RECEIPT).read_bytes()).hexdigest()
    authority = {
        "toolkit_rc_release": {
            "receipt_status": "READY_TOOLKIT_RC",
            "receipt_present": True,
            "handoff_ready": True,
            "release_run_id": 456,
            "release_environment": "toolkit-rc-release",
            "receipt_path": RECEIPT,
            "receipt_sha256": digest if receipt_digest_ok else "0" * 64,
            "candidate_version": "0.1.0rc99",
            "source_commit": source,
            "manifest_digest": MANIFEST_DIGEST,
        }
    }
    _write(root, "docs/authority/ecosystem-authority.json", json.dumps(authority))
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "register rc")
    return root, source


def test_a_toolkit_equal_to_the_rc_source_is_released(tmp_path: Path) -> None:
    root, source = _repository(tmp_path)

    result = pin.check(root)

    assert result["toolkit_matches_rc"] is True
    assert result["differing_files"] == []
    assert result["source_commit"] == source
    assert pin.main(["--root", str(root), "--release"]) == 0


@pytest.mark.parametrize(
    "changed",
    [
        "packages/custos-strategy-toolkit/src/base.py",
        "packages/custos-strategy-toolkit-nautilus/src/adapter.py",
    ],
)
def test_any_toolkit_change_after_the_rc_refuses_the_release(tmp_path: Path, changed: str) -> None:
    root, _ = _repository(tmp_path)
    _write(root, changed, "CHANGED = 2\n")
    _git(root, "commit", "-q", "-am", "toolkit change")

    result = pin.check(root)

    assert result["toolkit_matches_rc"] is False
    assert result["differing_files"] == [changed]
    assert pin.main(["--root", str(root), "--release"]) == 1
    # Without --release the same state is only reported.
    assert pin.main(["--root", str(root)]) == 0


def test_a_change_outside_the_toolkit_does_not_need_an_rc(tmp_path: Path) -> None:
    root, _ = _repository(tmp_path)
    _write(root, "src/custos/runner.py", "RUNNER = 2\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "runner change")

    assert pin.check(root)["toolkit_matches_rc"] is True


def test_a_receipt_that_differs_from_its_registered_digest_is_refused(tmp_path: Path) -> None:
    root, _ = _repository(tmp_path, receipt_digest_ok=False)

    with pytest.raises(pin.ReleasePinError, match="differs from its registered digest"):
        pin.check(root)
    assert pin.main(["--root", str(root), "--release"]) == 2


def test_an_rc_that_is_not_ready_is_refused(tmp_path: Path) -> None:
    root, _ = _repository(tmp_path)
    path = root / "docs/authority/ecosystem-authority.json"
    document = json.loads(path.read_text())
    document["toolkit_rc_release"]["receipt_status"] = "PENDING"
    path.write_text(json.dumps(document))

    with pytest.raises(pin.ReleasePinError, match="not READY_TOOLKIT_RC"):
        pin.check(root)


def test_a_record_retargeted_to_a_toolkit_change_is_refused(tmp_path: Path) -> None:
    """The record is not covered by the receipt digest, so it cannot move the baseline."""

    root, _ = _repository(tmp_path)
    _write(root, "packages/custos-strategy-toolkit/src/base.py", "CHANGED = 2\n")
    _git(root, "commit", "-q", "-am", "toolkit change")
    changed = _git(root, "rev-parse", "HEAD")
    path = root / "docs/authority/ecosystem-authority.json"
    document = json.loads(path.read_text())
    document["toolkit_rc_release"]["source_commit"] = changed
    path.write_text(json.dumps(document))

    with pytest.raises(pin.ReleasePinError, match="source_commit .* differs from its receipt"):
        pin.check(root)
    assert pin.main(["--root", str(root), "--release"]) == 2


@pytest.mark.parametrize(
    ("field", "value"),
    [("candidate_version", "0.1.0rcY"), ("manifest_digest", "sha256:" + "b" * 64)],
)
def test_a_record_that_disagrees_with_its_receipt_is_refused(
    tmp_path: Path, field: str, value: str
) -> None:
    root, _ = _repository(tmp_path)
    path = root / "docs/authority/ecosystem-authority.json"
    document = json.loads(path.read_text())
    document["toolkit_rc_release"][field] = value
    path.write_text(json.dumps(document))

    with pytest.raises(pin.ReleasePinError, match=f"{field} .* differs from its receipt"):
        pin.check(root)


def _replace_record(root: Path, change) -> None:
    path = root / RECEIPT
    receipt = json.loads(path.read_bytes())
    registry = root / "docs/authority/ecosystem-authority.json"
    doc = json.loads(registry.read_bytes())
    release = doc["toolkit_rc_release"]
    change(receipt, release)
    path.write_text(json.dumps(receipt) + "\n")
    release["receipt_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    registry.write_text(json.dumps(doc))
    _git(root, "commit", "-qam", "change both records")


def test_a_source_with_identical_files_on_unrelated_history_is_refused(tmp_path: Path) -> None:
    root, source = _repository(tmp_path)
    unrelated = _git(root, "commit-tree", f"{source}^{{tree}}", "-m", "another root")

    def retarget(receipt, release):
        for doc in (receipt, release, receipt["publication_receipt"]):
            doc["source_commit"] = unrelated

    _replace_record(root, retarget)
    with pytest.raises(pin.ReleasePinError, match="ancestor"):
        pin.check(root)


@pytest.mark.parametrize(
    ("where", "key", "bad"),
    [
        ("receipt", "ready", False),
        ("receipt", "remote_publication_verified", False),
        ("receipt", "authority_registered", False),
        ("receipt", "production_signature_verified", False),
        ("receipt", "final_blockers", ["not issued"]),
        ("publication", "candidate_version", "0.1.0rc1"),
        ("publication", "source_commit", "0" * 40),
        ("publication", "tag_readback_verified", False),
        ("publication", "workflow_run_id", 123),
        ("publication", "manifest_commit_verified", False),
        ("publication", "descriptor_readback_verified", False),
        ("registry", "release_environment", "development"),
        ("registry", "release_run_id", True),
    ],
)
def test_matching_digests_do_not_prove_a_completed_release(tmp_path, where, key, bad):
    root, _ = _repository(tmp_path)

    def alter(receipt, release):
        record = {
            "receipt": receipt,
            "publication": receipt["publication_receipt"],
            "registry": release,
        }[where]
        record[key] = bad

    _replace_record(root, alter)
    with pytest.raises(pin.ReleasePinError, match="release|publication"):
        pin.check(root)


def test_release_refuses_an_uncommitted_registration(tmp_path: Path) -> None:
    root, _ = _repository(tmp_path)
    path = root / "docs/authority/ecosystem-authority.json"
    path.write_bytes(path.read_bytes() + b"\n")
    assert pin.main(["--root", str(root), "--release"]) == 2
