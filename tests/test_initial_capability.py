"""Initial testnet onboarding must not advance an existing capability."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from custos.cli.subcommands import publish_capability as cli
from custos.core.runner_fact import RunnerCapabilityReceipt, runner_fact_capability_shape
from custos.core.runtime_identity import RUNTIME_IMAGE_DIGEST_ENV
from tests.test_publish_capability import (
    IMAGE_DIGEST,
    RUNNER_ID,
    SOURCE_REVISION,
    TENANT_ID,
    Publication,
    image_runtime,
)
from tests.test_publish_capability import publication as publication


def initial(state: Publication, *extra):
    parser = argparse.ArgumentParser()
    cli.register(parser.add_subparsers(dest="command"))
    return parser.parse_args(
        [
            "publish-capability",
            "--initial-onboarding",
            TENANT_ID,
            RUNNER_ID,
            SOURCE_REVISION,
            "--runner-toml",
            str(state.tmp_path / "runner.toml"),
            "--authority-path",
            str(state.receipt_path),
            *extra,
        ]
    )


@pytest.fixture
def onboarding(publication: Publication, monkeypatch):
    monkeypatch.setenv(RUNTIME_IMAGE_DIGEST_ENV, IMAGE_DIGEST)
    return publication


def test_repeat_reads_the_same_receipt_without_publishing(onboarding, capsys, monkeypatch):
    args = initial(onboarding)
    assert cli.run(args) == 0
    first = json.loads(capsys.readouterr().out)
    path = onboarding.receipt_path
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    receipt = RunnerCapabilityReceipt.load(path)
    assert first == {
        "state": "published",
        "tenant_id": TENANT_ID,
        "runner_id": RUNNER_ID,
        "capability_version": 1,
        "capability_version_id": str(receipt.capability_version_id),
        "manifest_digest": receipt.manifest_digest,
        "restart_required": True,
    }
    assert receipt.scope_bindings == ()
    manifest = receipt.capability_manifest
    assert manifest["runtime"] == image_runtime()
    assert (manifest["fact_kind_projectors"], manifest["runner_fact_contracts"]) == (
        runner_fact_capability_shape(opening_release=True)
    )
    inventory = manifest["runner_fact_contracts"]["risk"]["opening_inventory"]
    assert inventory["complete_models"] == ["binance-usdm-single-asset-one-way-v1"]
    assert inventory["runtime_artifact_digests"] == []
    assert manifest["runtime"]["image_digest"] == IMAGE_DIGEST
    assert all(not key.endswith("_scope_bindings") for key in manifest)
    monkeypatch.setattr(
        cli, "MachineCredentialHttpClient", Mock(side_effect=AssertionError("unexpected contact"))
    )
    assert cli.run(initial(onboarding)) == 0
    assert json.loads(capsys.readouterr().out) == {**first, "state": "existing"}
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert len(onboarding.posted) == 1


def test_retry_after_receipt_write_failure_reuses_the_exact_request(
    onboarding, capsys, monkeypatch
):
    with monkeypatch.context() as patch:
        patch.setattr(cli, "_write_receipt", Mock(side_effect=OSError("fixture-private-detail")))
        assert cli.run(initial(onboarding)) == 1
    assert not onboarding.receipt_path.exists()
    failure = capsys.readouterr()
    assert not failure.out
    assert "fixture-private-detail" not in failure.err
    assert cli.run(initial(onboarding)) == 0
    assert len(onboarding.posted) == 2
    assert onboarding.posted[0] == onboarding.posted[1]
    assert RunnerCapabilityReceipt.load(onboarding.receipt_path).capability_version == 1


@pytest.mark.parametrize(
    "case", ["tenant", "runner", "revision", "development", "override", "foreign_path"]
)
def test_wrong_identity_or_runtime_never_publishes(onboarding, case, monkeypatch, capsys):
    args = initial(onboarding)
    if case == "tenant":
        args.initial_onboarding[0] = "different"
    elif case == "runner":
        args.initial_onboarding[1] = "10000000-0000-4000-8000-000000000002"
    elif case == "revision":
        args.initial_onboarding[2] = "d" * 40
    elif case == "development":
        monkeypatch.delenv(RUNTIME_IMAGE_DIGEST_ENV)
    elif case == "override":
        args.capability_version = 2
    else:
        args.authority_path = onboarding.tmp_path / "another.json"
    assert cli.run(args) == 1
    assert not capsys.readouterr().out
    assert not onboarding.posted


@pytest.mark.parametrize(
    "change", ["malformed", "identity", "digest", "version", "key", "restart", "image", "symlink"]
)
def test_changed_receipt_or_image_stops_without_replacement(
    onboarding, change, monkeypatch, capsys
):
    assert cli.run(initial(onboarding)) == 0
    capsys.readouterr()
    path = onboarding.receipt_path
    data = json.loads(path.read_bytes())
    if change == "malformed":
        path.write_text("not a receipt")
    elif change == "symlink":
        other = path.with_name("elsewhere")
        path.rename(other)
        path.symlink_to(other)
    elif change == "image":
        monkeypatch.setenv(RUNTIME_IMAGE_DIGEST_ENV, "sha256:" + "d" * 64)
    else:
        key, value = {
            "identity": ("tenant_id", "another"),
            "digest": ("manifest_digest", "c" * 64),
            "version": ("capability_version", 2),
            "key": ("key_id", "another-key"),
            "restart": ("restart_required", False),
        }[change]
        data[key] = value
        path.write_text(json.dumps(data))
    before = path.read_bytes()
    assert cli.run(initial(onboarding)) == 1
    assert not capsys.readouterr().out
    assert path.read_bytes() == before
    assert len(onboarding.posted) == 1


def test_existing_only_cannot_recreate_a_lost_receipt(onboarding, capsys):
    args = initial(onboarding, "--existing-only")
    assert cli.run(args) == 1
    assert not capsys.readouterr().out
    assert not onboarding.posted
    assert cli.run(initial(onboarding)) == 0
    capsys.readouterr()
    assert cli.run(args) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "existing"
    assert len(onboarding.posted) == 1


def test_initial_machine_state_must_match_the_readback_root(onboarding):
    cli.RunnerToml.read(None).machine_vault_path = str(onboarding.tmp_path / "other")
    assert cli.run(initial(onboarding)) == 1
    assert not onboarding.posted


def test_wrong_proof_digest_does_not_replace_the_receipt(onboarding, capsys):
    assert cli.run(initial(onboarding)) == 0
    capsys.readouterr()
    path = onboarding.receipt_path
    data = json.loads(path.read_bytes())
    data["proof_digest"] = "e" * 64
    path.write_text(json.dumps(data))
    assert cli.run(initial(onboarding)) == 1
    assert not capsys.readouterr().out
    assert len(onboarding.posted) == 1


def test_second_initial_publisher_cannot_overlap_the_first(onboarding, capsys):
    import fcntl
    import os

    root = os.open(onboarding.tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(root, fcntl.LOCK_EX)
        assert onboarding.run(onboarding.template()) == 1
        assert cli.run(initial(onboarding)) == 1
        assert not capsys.readouterr().out
        assert not onboarding.posted
        assert not onboarding.receipt_path.exists()
    finally:
        os.close(root)
    assert cli.run(initial(onboarding)) == 0


@pytest.mark.parametrize(
    "field, wrong",
    [
        ("binding_status", "pending_projection"),
        ("proof_digest", "e" * 64),
        ("capability_version", True),
        ("key_version", True),
        ("restart_required", False),
    ],
)
def test_incomplete_response_is_not_installed(onboarding, capsys, monkeypatch, field, wrong):
    client = onboarding.client("", None)
    original = client.post
    client.post = lambda *a, **kw: {**original(*a, **kw), field: wrong}
    monkeypatch.setattr(cli, "MachineCredentialHttpClient", lambda *a: client)
    assert cli.run(initial(onboarding)) == 1
    assert not capsys.readouterr().out
    assert not onboarding.receipt_path.exists()


def test_initial_and_manual_publication_cannot_be_combined(onboarding):
    with pytest.raises(SystemExit):
        initial(onboarding, "--manifest", str(Path("manual.json")))


def test_non_initial_publication_still_advances(onboarding):
    assert onboarding.run(onboarding.template()) == 0
    assert onboarding.run(onboarding.template()) == 0
    assert [row["capability_version"] for row in onboarding.posted] == [1, 2]


def test_live_onboarding_never_publishes_with_simulation_only_authority(onboarding, monkeypatch):
    args = initial(onboarding, "--trading-mode", "live")
    client = Mock()
    client.verify_active.side_effect = cli.MachineCredentialError("paper only")
    monkeypatch.setattr(cli, "MachineCredentialHttpClient", Mock(return_value=client))
    assert cli.run(args) == 1
    client.verify_active.assert_called_once_with(require_live=True)
    client.post.assert_not_called()
    assert not onboarding.receipt_path.exists()
