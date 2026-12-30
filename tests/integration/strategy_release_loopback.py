"""Offline, unsigned producer input for the cross-repository activation drill.

Use either the cached pinned toolkit or two matching local test builds. Do not publish, fetch images, access a venue, or change a pin.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

from custos_strategy_publisher.artifact_build import ProducerIdentity, build_strategy_artifact_tree
from custos_strategy_publisher.artifact_typing import StrictStrategyTypingVerifier
from custos_strategy_publisher.template import template_source_inventory, template_strategy_spec
from custos_strategy_publisher.toolkit_authority import load_toolkit_authority
from custos_strategy_publisher.toolkit_registry import ToolkitRegistrySnapshotV1
from custos_strategy_publisher.wheel_archive import inspect_wheel

ROOT = Path(__file__).resolve().parents[2]
STRATEGY = "strategies/trend/supertrend"


def _candidate(cache: Path, expected: str):
    """Local build descriptors only. No registered RC or publication claim."""
    from custos_strategy_publisher.toolkit_authority import (
        CustosToolkitAuthorityV1,
        ExternalAuthorityReceiptV1,
        RegistryArtifactV1,
    )

    path = cache / "toolkit-rc-build-manifest-input.json"
    manifest = path.read_bytes()
    report = json.loads(manifest)
    revision = report["source_commit"]
    if (
        report["status"] != "BUILD_CANDIDATE_ONLY"
        or report["ready_receipt_created"] is not False
        or report["registry_accessed"] is not False
        or report["reproducible"] is not True
        or report["candidate_version"] != expected
        or report["builds"]["build-1"] != report["builds"]["build-2"]
    ):
        raise ValueError("not a reproducible, local-only test candidate")
    subprocess.run(
        [
            "git",
            "-C",
            str(ROOT),
            "diff",
            "--exit-code",
            "--quiet",
            revision,
            "--",
            "packages/custos-strategy-toolkit",
            "packages/custos-strategy-toolkit-nautilus",
        ],
        check=True,
    )

    blobs = {
        "manifest": manifest,
        "contract_asset_index": (
            ROOT / "docs/authority/strategy-contract-assets-v1.json"
        ).read_bytes(),
    }
    descriptors = {}
    for field, dist in [
        ("base_contracts", "custos-strategy-toolkit"),
        ("nautilus", "custos-strategy-toolkit-nautilus"),
    ]:
        d = report["builds"]["build-1"][dist]
        for name, folder, filename, digest, media in [
            (
                field + "_wheel",
                "dist/" + dist,
                d["filename"],
                d["sha256"],
                "application/vnd.pypa.wheel",
            ),
            (
                field + "_sbom",
                "evidence",
                d["sbom_input"]["path"],
                d["sbom_input"]["sha256"],
                "application/json",
            ),
        ]:
            if filename != Path(filename).name:
                raise ValueError("invalid build member name")
            data = (cache / "build-1" / folder / filename).read_bytes()
            if (
                hashlib.sha256(data).hexdigest() != digest
                or data != (cache / "build-2" / folder / filename).read_bytes()
            ):
                raise ValueError("toolkit passes differ")
            blobs[name] = data
            descriptors[name] = RegistryArtifactV1(
                name, filename, media, "sha256:" + digest, len(data)
            )
    index = blobs["contract_asset_index"]
    descriptors["contract_asset_index"] = RegistryArtifactV1(
        "contract_asset_index",
        "strategy-contract-assets-v1.json",
        "application/json",
        "sha256:" + hashlib.sha256(index).hexdigest(),
        len(index),
    )
    digest = hashlib.sha256(manifest).hexdigest()
    authority = CustosToolkitAuthorityV1(
        owner_repository="tesseract-trading/custos",
        authority_repository="local.test/unsigned",
        authority_commit=revision,
        source_commit=revision,
        candidate_version=report["candidate_version"],
        registry="local.alephain.test",
        repository="test-only/toolkit",
        manifest_digest="sha256:" + digest,
        manifest_size_bytes=len(manifest),
        authority_receipt=ExternalAuthorityReceiptV1(path.name, digest, len(manifest), manifest),
        publication_config=RegistryArtifactV1(
            "local", path.name, "application/json", "sha256:" + digest, len(manifest)
        ),
        publication_artifacts=(),
        **descriptors,
    )
    return authority, ToolkitRegistrySnapshotV1(**blobs)


def _pinned(cache: Path, pinned: dict):
    receipt = json.loads((cache / "fetch-receipt.json").read_bytes())
    authority = load_toolkit_authority(
        ROOT, candidate_version=pinned["version"], authority_commit=receipt["authority_commit"]
    )
    if authority.manifest_digest != pinned["manifest_digest"]:
        raise ValueError("producer toolkit differs from Custos authority")

    def blob(field: str) -> bytes:
        ref = getattr(authority, field)
        raw = (cache / ref.title).read_bytes()
        if len(raw) != ref.size_bytes or hashlib.sha256(raw).hexdigest() != ref.sha256:
            raise ValueError("toolkit content differs from pinned descriptor")
        return raw

    snapshot = ToolkitRegistrySnapshotV1(
        manifest=(cache / "manifest.json").read_bytes(),
        base_contracts_wheel=blob("base_contracts_wheel"),
        nautilus_wheel=blob("nautilus_wheel"),
        base_contracts_sbom=blob("base_contracts_sbom"),
        nautilus_sbom=blob("nautilus_sbom"),
        contract_asset_index=blob("contract_asset_index"),
    )
    return authority, snapshot


def build(output: Path) -> None:
    source = Path(os.environ["PS_TEST_ROOT"]).resolve(strict=True)
    cache = Path(os.environ["CUSTOS_TEST_TOOLKIT"]).resolve(strict=True)

    def git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(source), *args], text=True).strip()

    revision = git("rev-parse", "HEAD")
    if git("status", "--porcelain") or output.exists():
        raise ValueError("use a clean strategy checkout and a new output directory")
    lock = tomllib.loads((source / "toolchain.lock.toml").read_text(encoding="utf-8"))
    pinned = lock["toolkit"]
    readiness = os.environ.get("CUSTOS_TEST_PENDING_TOOLKIT")
    ref = lock["publisher"]["ref"]
    if readiness:
        from scripts.check_release_version import source_version
        from tests.integration.unsigned_runtime_build import install_runner, pending_version

        expected = pending_version(cache, Path(readiness).resolve(strict=True))
        authority, snapshot = _candidate(cache, expected)
        # Exercise the future issuer in a local unsigned tree. Never change
        # the producer's pinned workflow or the registry in this drill.
        ref = "v" + source_version(ROOT, "refs/heads/main", "local-rehearsal")
    elif (cache / "toolkit-rc-build-manifest-input.json").is_file():
        authority, snapshot = _candidate(cache, "0.1.0rc999999")
    else:
        authority, snapshot = _pinned(cache, pinned)
    producer = ProducerIdentity(
        repository="alchymia-labs/philosophers-stone",
        ghcr_repository="ghcr.io/alchymia-labs/philosophers-stone/strategy-releases",
        workflow_identity="https://github.com/"
        + lock["publisher"]["workflow"]
        + "@refs/tags/"
        + ref,
    )
    spec = template_strategy_spec(source, STRATEGY, producer)
    built = build_strategy_artifact_tree(
        spec=spec,
        producer=producer,
        inventory=template_source_inventory(source, STRATEGY, spec),
        authority=authority,
        toolkit=snapshot,
        producer_commit=revision,
        producer_worktree_clean=True,
        source_date_epoch=int(git("show", "-s", "--format=%ct", revision)),
        discovery_tag="loopback-check",
        output=output,
        typing_verifier=StrictStrategyTypingVerifier(),
    )
    # Install only the two verified toolkit wheels into this test directory.
    # The strategy stays archived until Custos's production verifier admits it.
    site = output / "toolkit"
    for content, distribution, requires, module in (
        (snapshot.base_contracts_wheel, "custos-strategy-toolkit", ">=3.11", "custos_toolkit"),
        (
            snapshot.nautilus_wheel,
            "custos-strategy-toolkit-nautilus",
            ">=3.12,<3.13",
            "custos_toolkit_nautilus",
        ),
    ):
        wheel = inspect_wheel(
            content,
            distribution=distribution,
            version=authority.candidate_version,
            requires_python=requires,
            required_modules=(module,),
        )
        for relative, payload in wheel.files:
            dest = site / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb") as stream:
                stream.write(payload)
    (output / "toolkit-identity.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "candidate_version": authority.candidate_version,
                "manifest_digest": authority.manifest_digest,
                "nautilus_wheel_sha256": authority.nautilus_wheel.sha256,
            }
        ),
        encoding="utf-8",
    )
    if readiness:
        install_runner(cache, output, authority.candidate_version, producer.workflow_identity)
    if git("rev-parse", "HEAD") != revision or git("status", "--porcelain"):
        raise RuntimeError("strategy source changed during build")
    print(
        "Built unsigned local strategy", spec.registered_name, revision, built.strategy_wheel_sha256
    )


if __name__ == "__main__":
    build(Path(sys.argv[1]))
