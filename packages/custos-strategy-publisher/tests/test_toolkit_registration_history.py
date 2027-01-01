"""Reproduce the history available to the reusable build, without remote access."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

from custos_strategy_publisher import cli, toolkit_fetch

RECEIPT = "docs/authority/receipts/custos-toolkit-rc10-authority-v1.json"
VERSION = "0.1.0rc10"
ROOT = Path(__file__).resolve().parents[3]


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def commit(root: Path, *paths: str) -> str:
    git(root, "add", "--", *paths)
    git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "test: isolated checkout",
        "--",
        *paths,
    )
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def registered(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "source"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / RECEIPT).parent.mkdir(parents=True)
    for path in (RECEIPT, RECEIPT + ".sha256"):
        (root / path).write_bytes((ROOT / path).read_bytes())
    revision = commit(root, RECEIPT, RECEIPT + ".sha256")
    (root / "later").write_text("other files change")
    commit(root, "later")
    return root, revision


def test_registration_commit_is_preserved_on_later_releases(registered: tuple[Path, str]) -> None:
    root, revision = registered
    assert cli._authority_commit(root, VERSION, None) == revision
    assert cli._authority_commit(root, VERSION, revision) == revision


def test_the_checkout_tip_is_not_the_receipt_origin(
    registered: tuple[Path, str], tmp_path: Path
) -> None:
    root, revision = registered
    checkout = tmp_path / "shallow"
    git(tmp_path, "clone", "--depth=1", "--no-tags", "-q", root.as_uri(), str(checkout))
    assert git(checkout, "rev-parse", "HEAD") != revision
    for requested in (None, revision):
        with pytest.raises(ValueError, match="history"):
            cli._authority_commit(checkout, VERSION, requested)


@pytest.mark.parametrize("case", ["override", "receipt", "sidecar", "rewrite", "readd", "symlink"])
def test_history_and_original_bytes_are_required(registered: tuple[Path, str], case: str) -> None:
    root, revision = registered
    receipt = root / RECEIPT
    checksum = root / (RECEIPT + ".sha256")
    if case == "override":
        revision = git(root, "rev-parse", "HEAD")
    elif case == "sidecar":
        checksum.write_bytes(checksum.read_bytes().replace(receipt.name.encode(), b"another.json"))
    elif case == "symlink":
        receipt.rename(root / "copied")
        receipt.symlink_to(root / "copied")
    else:
        data = receipt.read_bytes()
        if case == "readd":
            receipt.unlink()
            commit(root, RECEIPT)
        receipt.write_bytes(data if case == "readd" else data + b"\n")
        checksum.write_text(f"{hashlib.sha256(receipt.read_bytes()).hexdigest()}  {receipt.name}\n")
        if case in ("rewrite", "readd"):
            commit(root, RECEIPT, RECEIPT + ".sha256")
    with pytest.raises(ValueError):
        cli._authority_commit(root, VERSION, revision)


def test_fetch_refuses_a_different_commit_before_registry_access(
    registered: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _ = registered
    monkeypatch.setattr(
        toolkit_fetch, "fetch_pinned_wheels", lambda *_: pytest.fail("registry access")
    )
    assert (
        toolkit_fetch.main(
            [
                "--custos-root",
                str(root),
                "--output",
                str(tmp_path / "out"),
                "--toolkit-version",
                VERSION,
                "--authority-commit",
                git(root, "rev-parse", "HEAD"),
            ]
        )
        == 2
    )
