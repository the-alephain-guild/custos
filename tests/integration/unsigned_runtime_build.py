"""Bind a local rehearsal to the runner wheel and both unsigned toolkit builds.

This adapter lives in tests only. It cannot read a registry, issue a signature,
or write a READY toolkit authority. The publisher still needs an authorized rc.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.check_release_version import check_dist, source_version
from scripts.release_dist import build_runner, check_pins_agree

ROOT = Path(__file__).resolve().parents[2]


def _same(path: Path, reference) -> None:
    data = path.read_bytes()
    if len(data) != reference.size_bytes or hashlib.sha256(data).hexdigest() != reference.sha256:
        raise ValueError(f"changed unsigned candidate input: {path.name}")


def pending_version(cache: Path, readiness: Path) -> str:
    # The publisher pins its own typing tools. Keep the runner's Pydantic
    # contract in the same environment that prepared the unsigned release.
    return subprocess.check_output(
        [
            os.environ["CUSTOS_MATERIAL_PYTHON"],
            "-B",
            "-m",
            "tests.integration.unsigned_runtime_build",
            str(cache),
            str(readiness),
        ],
        text=True,
        cwd=ROOT,
    ).strip()


def verify_pending(cache: Path, readiness: Path) -> str:
    from custos_toolkit.contracts import ToolkitRcPendingReceiptV1

    pending = ToolkitRcPendingReceiptV1.model_validate_json(
        (readiness / "toolkit-rc-pending.json").read_bytes()
    )
    build = cache / "toolkit-rc-build-manifest-input.json"
    _same(build, pending.build_manifest)
    report = json.loads(build.read_bytes())
    head = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    if (
        set(report["builds"]) != {"build-1", "build-2"}
        or report["builds"]["build-1"] != report["builds"]["build-2"]
        or set(report["builds"]["build-1"])
        != {"custos-strategy-toolkit", "custos-strategy-toolkit-nautilus"}
        or report["status"] != "BUILD_CANDIDATE_ONLY"
        or report["ready_receipt_created"] is not False
        or report["registry_accessed"] is not False
        or report["reproducible"] is not True
    ):
        raise ValueError("not a reproducible local candidate")
    if (
        head != pending.source_commit
        or head != report["source_commit"]
        or pending.candidate_version != report["candidate_version"]
        or pending.source_date_epoch != report["source_date_epoch"]
    ):
        raise ValueError("pending toolkit and runner do not have the same source")
    _same(readiness / "toolkit-rc.intoto.json", pending.provenance_statement)
    _same(readiness / "toolkit-rc-dependency-locks.json", pending.dependency_lock_evidence)
    for sbom in pending.cyclonedx_sboms:
        _same(readiness / f"{sbom.distribution_name}.cdx.json", sbom.artifact)
        if sbom.wheel_sha256 != report["builds"]["build-1"][sbom.distribution_name]["sha256"]:
            raise ValueError("SBOM does not cover the candidate wheel")
    return pending.candidate_version


def install_runner(cache: Path, output: Path, toolkit_version: str, workflow: str) -> None:
    from custos_strategy_publisher.wheel_archive import inspect_wheel

    if os.environ.get("UV_OFFLINE") != "1" or os.environ.get("UV_NO_PYTHON_DOWNLOADS") != "1":
        raise ValueError("runner rehearsal requires offline build tools")
    runner_version = source_version(ROOT, "refs/heads/main", "local-rehearsal")
    if not workflow.endswith("@refs/tags/v" + runner_version):
        raise ValueError("runner package and target publisher tag differ")
    report = json.loads((cache / "toolkit-rc-build-manifest-input.json").read_bytes())
    with TemporaryDirectory(dir=output) as tmp:
        dist = Path(tmp).resolve()
        build_runner(ROOT, dist, toolkit_version, expected_commit=report["source_commit"])
        check_dist(dist, runner_version)
        for name, record in report["builds"]["build-1"].items():
            expected = f"{name.replace('-', '_')}-{toolkit_version}-py3-none-any.whl"
            if record["filename"] != expected or name not in (
                "custos-strategy-toolkit",
                "custos-strategy-toolkit-nautilus",
            ):
                raise ValueError("unexpected candidate wheel name")
            wheel = cache / "build-1" / "dist" / name / expected
            data = wheel.read_bytes()
            if hashlib.sha256(data).hexdigest() != record["sha256"]:
                raise ValueError("changed toolkit wheel")
            (dist / wheel.name).write_bytes(data)
        check_pins_agree(dist, toolkit_version)
        raw = next(dist.glob("custos_runner-*.whl")).read_bytes()
        package = inspect_wheel(
            raw,
            distribution="custos-runner",
            version=runner_version,
            requires_python=">=3.11",
            required_modules=("custos",),
        )
        for relative, payload in package.files:
            path = output / "runner" / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as stream:
                stream.write(payload)
        identity = {
            "source_commit": report["source_commit"],
            "runner_version": runner_version,
            "runner_wheel_sha256": hashlib.sha256(raw).hexdigest(),
            "toolkit_version": toolkit_version,
            "target_workflow": workflow,
            "published": False,
            "signed": False,
        }
        (output / "local-runner.json").write_text(json.dumps(identity, sort_keys=True) + "\n")
        print("Prepared local unsigned runner", runner_version, "with", toolkit_version)


if __name__ == "__main__":
    import sys

    print(verify_pending(Path(sys.argv[1]), Path(sys.argv[2])))
