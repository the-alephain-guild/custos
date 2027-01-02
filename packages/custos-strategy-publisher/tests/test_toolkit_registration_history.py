"""Reproduce the history available to the reusable build, without remote access."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from custos_strategy_publisher import cli, toolkit_fetch

RECEIPT = "docs/authority/receipts/custos-toolkit-rc10-authority-v1.json"
VERSION = "0.1.0rc10"
ECOSYSTEM = "docs/authority/ecosystem-authority.json"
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
    receipt = json.loads((root / RECEIPT).read_bytes())
    pub = receipt["publication_receipt"]
    address = f"{pub['registry']}/{pub['repository']}"
    record = {
        "receipt_status": "READY_TOOLKIT_RC",
        "receipt_present": True,
        "handoff_ready": True,
        "receipt_path": RECEIPT,
        "receipt_sha256": hashlib.sha256((root / RECEIPT).read_bytes()).hexdigest(),
        "candidate_version": VERSION,
        "source_commit": receipt["source_commit"],
        "registry_repository": address,
        "manifest_digest": pub["manifest_digest"],
        "oci_coordinate": f"{address}@{pub['manifest_digest']}",
    }
    (root / ECOSYSTEM).write_text(json.dumps({"toolkit_rc_release": record}))
    commit(root, ECOSYSTEM)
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


def test_build_checks_all_declared_pins_before_it_asks_for_registry_access(
    registered: tuple[Path, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse

    from custos_strategy_publisher import template

    checkout, _ = registered
    repo = tmp_path / "producer"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    monkeypatch.setattr(template, "template_strategy_spec", lambda *_: object())
    monkeypatch.setattr(template, "template_source_inventory", lambda *_: object())

    class ReachedRegistry(Exception):
        pass

    def credentials(*_args: object) -> str:
        raise ReachedRegistry

    monkeypatch.setattr(cli, "_from_environment", credentials)
    receipt = json.loads((checkout / RECEIPT).read_bytes())
    pub = receipt["publication_receipt"]
    names = [layer["title"] for layer in pub["layers"] if layer["role"].endswith(".wheel")]
    workflow = "the-alephain-guild/custos/.github/workflows/publish-strategy-release.yml"
    revision = git(checkout, "rev-parse", "HEAD")
    args = argparse.Namespace(
        repo_root=repo,
        custos_root=checkout,
        producer_repository="example/producer",
        ghcr_repository=None,
        strategy="strategies/example/test",
        toolkit_version=None,
        authority_commit=None,
        workflow_identity=f"https://github.com/{workflow}@refs/tags/v0.8.0",
    )
    values = {
        "version": VERSION,
        "registry": pub["registry"],
        "repository": pub["repository"],
        "manifest_digest": pub["manifest_digest"],
        "wheels": names,
    }
    path = repo / "toolchain.lock.toml"

    def write(**changes: object) -> None:
        data = values | changes
        lines = ["schema_version = 1", "[toolkit]"] + [
            f"{k} = {json.dumps(data[k])}" for k in values
        ]
        lines += [
            "[publisher]",
            f'workflow = "{data.get("workflow", workflow)}"',
            f'ref = "{data.get("ref", "v0.8.0")}"',
            "[runner]",
            f'revision = "{data.get("revision", revision)}"',
            'package_version = "0.8.0"',
        ]
        path.write_text("\n".join(lines) + "\n")
        commit(repo, path.name)

    write()
    with pytest.raises(ReachedRegistry):
        cli.run_build(args)
    # The checkout may retain earlier valid receipts. Only the one registered
    # for the runner revision may supply the build behind this particular pin.
    original = (checkout / ECOSYSTEM).read_bytes()
    (checkout / ECOSYSTEM).write_bytes(b"{}")
    with pytest.raises(ReachedRegistry):
        cli.run_build(args)
    (checkout / ECOSYSTEM).write_bytes(original)
    for field, value in [
        ("manifest_digest", "sha256:" + "1" * 64),
        ("repository", "another/repo"),
        ("registry", "registry.invalid"),
        ("wheels", [names[0], names[0]]),
        ("workflow", "other/repo/.github/workflows/foo.yml"),
        ("ref", "v0.7.0"),
        ("revision", "1" * 40),
    ]:
        write(**{field: value})
        with pytest.raises(cli.ReleaseCommandError, match="toolchain.lock.toml"):
            cli.run_build(args)

    record = json.loads(original)["toolkit_rc_release"]
    accepted = []
    for field, value in {
        "receipt_status": "pending",
        "receipt_present": 1,
        "handoff_ready": False,
        "candidate_version": "0.1.0rc11",
        "source_commit": "f" * 40,
        "registry_repository": "ghcr.io/other/toolkit",
        "manifest_digest": "sha256:" + "b" * 64,
        "oci_coordinate": "ghcr.io/other/toolkit@" + pub["manifest_digest"],
        "receipt_sha256": "1" * 64,
        "receipt_path": RECEIPT.replace("rc10", "rc11"),
    }.items():
        (checkout / ECOSYSTEM).write_text(
            json.dumps({"toolkit_rc_release": record | {field: value}})
        )
        write(revision=commit(checkout, ECOSYSTEM))
        (checkout / ECOSYSTEM).write_bytes(original)
        try:
            cli.run_build(args)
        except ReachedRegistry:
            accepted.append(field)
        except ValueError as exc:
            assert "runner toolkit" in str(exc)
    assert not accepted, accepted


@pytest.mark.parametrize(
    "body",
    [
        '[toolkit]\nversion = ""\n',
        'schema_version = true\n[toolkit]\nversion = "0.1.0rc10"\n',
        'schema_version = 2\n[toolkit]\nversion = "0.1.0rc10"\n',
    ],
)
def test_an_explicit_version_cannot_replace_an_invalid_lock(tmp_path: Path, body: str) -> None:
    (tmp_path / "toolchain.lock.toml").write_text(body)
    with pytest.raises(cli.ReleaseCommandError, match="toolchain.lock.toml"):
        cli._toolkit_version(cli._toolchain_lock(tmp_path), VERSION)


def test_explicit_version_without_a_lock_and_a_version_only_lock(tmp_path: Path) -> None:
    assert cli._toolkit_version(cli._toolchain_lock(tmp_path), VERSION) == VERSION
    (tmp_path / "toolchain.lock.toml").write_text(f'[toolkit]\nversion = "{VERSION}"\n')
    lock = cli._toolchain_lock(tmp_path)
    assert cli._toolkit_version(lock, None) == VERSION
    with pytest.raises(cli.ReleaseCommandError):
        cli._toolkit_version(lock, "0.1.0rc11")
