"""Local Git history checks for release and candidate selection."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_main_ancestry.py"
MAIN = "refs/heads/main"
TRACKING = "refs/remotes/origin/main"
TAG = "refs/tags/v1.2.3"


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(root.resolve()), *args],
        text=True,
        env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
    ).strip()


def commit(root: Path, message: str) -> str:
    assert git(root, "status", "--short") == ""
    git(root, "commit", "--quiet", "--allow-empty", "-m", message)
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def history(tmp_path: Path) -> Path:
    root = tmp_path / "history with spaces"
    root.mkdir()
    git(root, "init", "--quiet", "--initial-branch=main")
    git(root, "config", "user.name", "History Fixture")
    git(root, "config", "user.email", "history@example.invalid")
    commit(root, "first")
    tip = commit(root, "second")
    git(root, "update-ref", TRACKING, tip)
    return root


def check(
    root: Path, revision: str, ref: str = MAIN, *, check_head: bool = False
) -> subprocess.CompletedProcess[str]:
    assert SCRIPT.is_file(), "missing shared ancestry check"
    return subprocess.run(
        [
            sys.executable,
            "-B",
            str(SCRIPT),
            "--source-revision",
            revision,
            "--source-ref",
            ref,
            *(["--check-head"] if check_head else []),
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
    )


def test_manual_main_and_prior_commit(history: Path) -> None:
    tip = git(history, "rev-parse", "HEAD")
    previous = git(history, "rev-parse", "HEAD^")
    assert check(history, tip, check_head=True).returncode == 0
    assert check(history, previous).returncode == 0
    wrong_checkout = check(history, previous, check_head=True)
    assert wrong_checkout.returncode == 2
    assert "checkout" in wrong_checkout.stderr


@pytest.mark.parametrize("annotated", [False, True])
def test_tag_must_resolve_to_the_selected_commit(history: Path, annotated: bool) -> None:
    tip = git(history, "rev-parse", "HEAD")
    git(history, "tag", *(["-a", "-m", "fixture"] if annotated else []), "v1.2.3", tip)
    assert check(history, tip, TAG, check_head=True).returncode == 0
    previous = git(history, "rev-parse", "HEAD^")
    moved = check(history, previous, TAG)
    assert moved.returncode == 2
    assert "tag" in moved.stderr
    if annotated:
        tag_object = git(history, "rev-parse", TAG)
        assert check(history, tag_object).returncode != 0


def test_tag_on_a_side_branch_is_not_eligible(history: Path) -> None:
    assert not git(history, "status", "--short")
    git(history, "switch", "--quiet", "-c", "topic", "HEAD^")
    side = commit(history, "side")
    git(history, "tag", "v1.2.3", side)
    result = check(history, side, TAG, check_head=True)
    assert result.returncode == 2
    assert "not an ancestor" in result.stderr


def test_tag_ahead_of_remote_main_fails_until_remote_main_catches_up(history: Path) -> None:
    revision = commit(history, "local release commit")
    git(history, "tag", "v1.2.3", revision)
    assert check(history, revision, TAG, check_head=True).returncode == 2
    git(history, "update-ref", TRACKING, revision)
    assert check(history, revision, TAG, check_head=True).returncode == 0


def test_rechecks_remote_main_instead_of_local_branch_or_prior_success(history: Path) -> None:
    revision = git(history, "rev-parse", "HEAD")
    assert check(history, revision).returncode == 0
    git(history, "update-ref", TRACKING, "HEAD^")
    result = check(history, revision)
    assert result.returncode == 2
    assert "not an ancestor" in result.stderr


def test_missing_commit_is_not_a_negative_ancestry_result(history: Path) -> None:
    result = check(history, "a" * 40)
    assert result.returncode == 4
    assert "cannot determine" in result.stderr
    assert "not an ancestor" not in result.stderr


def test_missing_tag_and_missing_remote_main(history: Path, tmp_path: Path) -> None:
    tip = git(history, "rev-parse", "HEAD")
    assert check(history, tip, TAG).returncode == 4
    git(tmp_path, "init", "--quiet", "--initial-branch=main")
    git(tmp_path, "fetch", "--quiet", "--no-tags", str(history), "main")
    result = check(tmp_path, tip)
    assert result.returncode == 4
    assert "cannot determine" in result.stderr


def test_shallow_checkout_is_distinct_even_when_head_matches(history: Path, tmp_path: Path) -> None:
    shallow = tmp_path / "shallow"
    git(tmp_path, "clone", "--quiet", "--depth=1", history.as_uri(), str(shallow))
    revision = git(shallow, "rev-parse", "HEAD")
    assert git(shallow, "rev-parse", "--is-shallow-repository") == "true"
    result = check(shallow, revision, check_head=True)
    assert result.returncode == 3
    assert "fetch-depth: 0" in result.stderr


@pytest.mark.parametrize(
    "ref", ["refs/heads/topic", "v1.2.3", "refs/tags/v1.2", "refs/tags/v1.2.3-rc1"]
)
def test_only_production_source_refs_are_accepted(history: Path, ref: str) -> None:
    assert check(history, git(history, "rev-parse", "HEAD"), ref).returncode == 2


@pytest.mark.parametrize("revision", ["main", "HEAD", "aaaaaaa", "A" * 40])
def test_requires_a_full_commit_id(history: Path, revision: str) -> None:
    assert check(history, revision).returncode == 2
