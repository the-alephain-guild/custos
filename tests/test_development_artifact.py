from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from custos_toolkit.contracts.strategy_execution import DevelopmentSourceRefV1

from custos.artifacts.development_source import (
    DevelopmentSourceVerificationError,
    canonical_development_source_digest,
    verify_development_artifact,
)

PS_PRODUCER = "alchymia-labs/philosophers-stone"
ACCEPTED = frozenset({PS_PRODUCER})


def _canonical(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _descriptor(path: str, content: bytes) -> dict[str, object]:
    return {
        "path": path,
        "sha256": hashlib.sha256(content).hexdigest(),
        "size_bytes": len(content),
    }


def _store(
    root: Path, producer: str = PS_PRODUCER, *, mode: str = "sandbox"
) -> tuple[DevelopmentSourceRefV1, str, Path]:
    wheel = b"deterministic development wheel"
    strategy_manifest = _canonical(
        {
            "base_contracts_version": "0.1.0",
            "engine": "nautilus",
            "engine_toolkit_version": "0.1.0",
            "entry_point": "alephain_strategy_supertrend.runtime:SuperTrendRuntimeAdapterV1",
            "entry_point_group": "alephain.strategy_runtime.v1",
            "schema_version": 1,
        }
    )
    wheel_path = "layers/alephain_strategy_supertrend-2.1.0-py3-none-any.whl"
    strategy_manifest_path = "layers/strategy-manifest-v1.json"
    source_tree_digest = "1" * 64
    toolkit_digest = "2" * 64
    build_manifest = _canonical(
        {
            "artifacts": {
                "strategy_manifest": _descriptor(strategy_manifest_path, strategy_manifest),
                "strategy_wheel": _descriptor(wheel_path, wheel),
            },
            "entry_point_group": "alephain.strategy_runtime.v1",
            "entry_point_name": ("alephain_strategy_supertrend.runtime:SuperTrendRuntimeAdapterV1"),
            "producer_repository": producer,
            "schema_version": "alephain.strategy-development-build-manifest.v1",
            "strategy_coordinate": "ps://strategy/trend/supertrend@2.1.0",
            "strategy_source_tree_sha256": source_tree_digest,
            "toolkit_source_digest_profile": "sha256-canonical-custos-toolkit-source-v1",
            "toolkit_source_sha256": toolkit_digest,
            "toolkit_version": "0.1.0",
        }
    )
    files = {
        "development-build-manifest-v1.json": build_manifest,
        strategy_manifest_path: strategy_manifest,
        wheel_path: wheel,
    }
    source_digest = canonical_development_source_digest(files)
    source_root = root / "sha256" / source_digest
    for relative, content in files.items():
        target = source_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    receipt = _canonical(
        {
            "build_manifest_sha256": hashlib.sha256(build_manifest).hexdigest(),
            "external_publication_completed": False,
            "producer_repository": producer,
            "promotable": False,
            "publication_kind": "content-addressed-directory-v1",
            "schema_version": ("alephain.strategy-artifact-development-publication-receipt.v1"),
            "source_digest_profile": "sha256-canonical-directory-v1",
            "source_sha256": source_digest,
            "strategy_coordinate": "ps://strategy/trend/supertrend@2.1.0",
            "strategy_source_tree_sha256": source_tree_digest,
            "toolkit_source_sha256": toolkit_digest,
            "toolkit_version": "0.1.0",
            "trading_mode": mode,
        }
    )
    receipt_digest = hashlib.sha256(receipt).hexdigest()
    receipt_path = root / "receipts/sha256" / f"{receipt_digest}.json"
    receipt_path.parent.mkdir(parents=True)
    receipt_path.write_bytes(receipt)
    return (
        DevelopmentSourceRefV1(
            schema_version=1,
            source_path=str(source_root),
            source_sha256=source_digest,
            trading_mode=mode,
            promotable=False,
        ),
        receipt_digest,
        source_root,
    )


@pytest.mark.parametrize(("mode", "other"), [("testnet", "sandbox"), ("sandbox", "testnet")])
def test_development_artifact_mode_binding(tmp_path: Path, mode: str, other: str) -> None:
    ref, digest, _ = _store(tmp_path, mode=mode)
    options = dict(
        publication_receipt_digest=digest, configured_root=tmp_path, accepted_producers=ACCEPTED
    )
    with pytest.raises(DevelopmentSourceVerificationError):
        verify_development_artifact(ref, runtime_mode=other, **options)
    with pytest.raises(DevelopmentSourceVerificationError, match="receipt authority differs"):
        verify_development_artifact(
            ref.model_copy(update={"trading_mode": other}), runtime_mode=other, **options
        )
    verified = verify_development_artifact(ref, runtime_mode=mode, **options)
    assert verified.publication_receipt["trading_mode"] == mode


@pytest.mark.parametrize("mode", ["sandbox", "testnet"])
def test_cli_checks_selected_mode_and_explicit_producer(tmp_path: Path, mode: str) -> None:
    import os
    import subprocess
    import sys

    ref, digest, _ = _store(tmp_path, mode=mode)
    command = [
        sys.executable,
        "scripts/verify_development_artifact.py",
        "--artifact-root",
        str(tmp_path),
        "--source-sha256",
        ref.source_sha256,
        "--publication-receipt-digest",
        digest,
        "--mode",
        mode,
    ]
    env = {**os.environ, "CUSTOS_DEVELOPMENT_PRODUCER_REPOSITORIES": ""}
    rejected = subprocess.run(command, capture_output=True, text=True, env=env)
    assert rejected.returncode == 1 and "no producer" in rejected.stderr
    env["CUSTOS_DEVELOPMENT_PRODUCER_REPOSITORIES"] = PS_PRODUCER
    run = subprocess.run(command, capture_output=True, text=True, env=env, check=True)
    assert json.loads(run.stdout)["trading_mode"] == mode
    for other in ["live", "sandbox" if mode == "testnet" else "testnet"]:
        assert subprocess.run([*command[:-1], other], capture_output=True, env=env).returncode != 0


def test_development_artifact_verifies_minimal_local_manifest(tmp_path: Path) -> None:
    source_ref, receipt_digest, _ = _store(tmp_path)

    verified = verify_development_artifact(
        source_ref,
        publication_receipt_digest=receipt_digest,
        configured_root=tmp_path,
        runtime_mode="sandbox",
        accepted_producers=ACCEPTED,
    )

    assert verified.entry_point_group == "alephain.strategy_runtime.v1"
    assert verified.strategy_manifest["engine"] == "nautilus"
    assert verified.publication_receipt["promotable"] is False


def test_development_artifact_rejects_live_and_byte_drift(tmp_path: Path) -> None:
    source_ref, receipt_digest, source_root = _store(tmp_path)
    with pytest.raises(DevelopmentSourceVerificationError, match="restricted to sandbox"):
        verify_development_artifact(
            source_ref,
            publication_receipt_digest=receipt_digest,
            configured_root=tmp_path,
            runtime_mode="live",
            accepted_producers=ACCEPTED,
        )

    (source_root / "layers/strategy-manifest-v1.json").write_bytes(b"{}")
    with pytest.raises(DevelopmentSourceVerificationError, match="source digest differs"):
        verify_development_artifact(
            source_ref,
            publication_receipt_digest=receipt_digest,
            configured_root=tmp_path,
            runtime_mode="sandbox",
            accepted_producers=ACCEPTED,
        )


def test_a_development_source_from_a_listed_producer_verifies(tmp_path: Path) -> None:
    source_ref, receipt_digest, _ = _store(tmp_path, producer="example-owner/example-strategies")

    verified = verify_development_artifact(
        source_ref,
        publication_receipt_digest=receipt_digest,
        configured_root=tmp_path,
        runtime_mode="sandbox",
        accepted_producers=frozenset({PS_PRODUCER, "example-owner/example-strategies"}),
    )

    assert verified.publication_receipt["producer_repository"] == "example-owner/example-strategies"


def test_a_development_source_from_an_unlisted_producer_is_refused(tmp_path: Path) -> None:
    source_ref, receipt_digest, _ = _store(tmp_path, producer="example-owner/example-strategies")

    with pytest.raises(DevelopmentSourceVerificationError, match="not an accepted producer"):
        verify_development_artifact(
            source_ref,
            publication_receipt_digest=receipt_digest,
            configured_root=tmp_path,
            runtime_mode="sandbox",
            accepted_producers=ACCEPTED,
        )


def test_no_accepted_producer_refuses_every_development_source(tmp_path: Path) -> None:
    source_ref, receipt_digest, _ = _store(tmp_path)

    with pytest.raises(DevelopmentSourceVerificationError, match="no producer is accepted"):
        verify_development_artifact(
            source_ref,
            publication_receipt_digest=receipt_digest,
            configured_root=tmp_path,
            runtime_mode="sandbox",
            accepted_producers=frozenset(),
        )
