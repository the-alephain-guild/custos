"""Verify the release step and both packaged versions without signing or publishing."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest
import yaml

from scripts.check_release_version import check_dist, source_version

ROOT = Path(__file__).resolve().parents[1]
VERSION = "0.9.0"
TAG = f"v{VERSION}"
REF = f"refs/tags/{TAG}"


def project(root: Path) -> None:
    (root / "pyproject.toml").write_text(f'[project]\nname="custos-runner"\nversion="{VERSION}"\n')
    (root / "uv.lock").write_text(
        f'[[package]]\nname="custos-runner"\nversion="{VERSION}"\nsource={{editable="."}}\n'
    )
    (root / "CHANGELOG.md").write_text(
        f"## [{VERSION}]\n\nCandidate notes.\n\n## [0.8.0]\nOlder release.\n"
    )


def test_the_workflow_refuses_mislabelling_before_build_and_checks_again_before_signing(
    tmp_path: Path,
):
    jobs = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())["jobs"]
    steps = jobs["build-docker"]["steps"]
    names = [step["name"] for step in steps]
    resolve = names.index("Resolve package version")
    build = names.index("Build reproducible wheel inputs")
    assert resolve < build < names.index("Sign the runner and verify all release inputs")
    commands = steps[build]["run"]
    assert (
        commands.index("make dist-release")
        < commands.index("scripts/check_release_version.py")
        < commands.index("sha256sum")
    )
    assert '--image-tag "$IMAGE_TAG" --dist dist' in commands
    project(tmp_path)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/check_release_version.py").write_bytes(
        (ROOT / "scripts/check_release_version.py").read_bytes()
    )
    output = tmp_path / "output"

    def run(ref: str, tag: str) -> int:
        env = {
            "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
            "GITHUB_OUTPUT": str(output),
            "GITHUB_REF": ref,
            "IMAGE_TAG": tag,
            "GITHUB_REF_NAME": ref.split("/")[-1],
        }
        return subprocess.run(
            ["bash", "-c", steps[resolve]["run"]], cwd=tmp_path, env=env, check=False
        ).returncode

    assert run("refs/tags/v0.8.0", "v0.8.0") != 0
    assert run(REF, "v0.8.0") != 0
    assert run("refs/heads/main", "v0.8.0") != 0
    assert not output.exists()
    assert run("refs/heads/main", "first-candidate-01") == 0
    assert run(REF, TAG) == 0
    assert output.read_text().splitlines() == ["version=0.9.0"] * 2


@pytest.mark.parametrize("file", ["CHANGELOG.md", "pyproject.toml", "uv.lock"])
def test_version_metadata_must_be_consistent(tmp_path: Path, file: str):
    project(tmp_path)
    path = tmp_path / file
    path.write_text(path.read_text().replace(VERSION, "0.8.9"))
    with pytest.raises(ValueError):
        source_version(tmp_path, REF, TAG)


def distributions(root: Path, wheel: str, sdist: str) -> None:
    stem = f"custos_runner-{VERSION}"

    def metadata(version: str) -> bytes:
        return f"Name: custos-runner\nVersion: {version}\n\n".encode()

    with zipfile.ZipFile(root / f"{stem}-py3-none-any.whl", "w") as out:
        out.writestr(f"{stem}.dist-info/METADATA", metadata(wheel))
    with tarfile.open(root / f"{stem}.tar.gz", "w:gz") as tar:
        entry = tarfile.TarInfo(f"{stem}/PKG-INFO")
        data = metadata(sdist)
        entry.size = len(data)
        tar.addfile(entry, io.BytesIO(data))


@pytest.mark.parametrize(
    "wheel,sdist", [("0.8.0", VERSION), (VERSION, "0.8.0"), ("0.9.0\nVersion: 0.8.0", VERSION)]
)
def test_renamed_distribution_cannot_claim_the_current_release(
    tmp_path: Path, wheel: str, sdist: str
):
    distributions(tmp_path, wheel, sdist)
    with pytest.raises(ValueError, match="metadata"):
        check_dist(tmp_path, VERSION)


def test_only_a_single_matching_runner_pair_can_be_signed(tmp_path: Path):
    distributions(tmp_path, VERSION, VERSION)
    (tmp_path / "custos_strategy_toolkit-0.1.0rc12-py3-none-any.whl").touch()
    check_dist(tmp_path, VERSION)
    (tmp_path / "custos_runner-0.8.0-py3-none-any.whl").touch()
    with pytest.raises(ValueError, match="runner wheel"):
        check_dist(tmp_path, VERSION)


@pytest.mark.parametrize(
    "problem",
    ["valid", "pending", "stale", "wrong_engine", "wrong_section", "duplicate", "no_manifest"],
)
def test_signing_requires_notes_for_the_built_toolkit_and_engine(tmp_path: Path, problem: str):
    project(tmp_path)
    engine = tmp_path / "packages/custos-strategy-toolkit-nautilus/pyproject.toml"
    engine.parent.mkdir(parents=True)
    engine.write_text('[project]\ndependencies=["nautilus-trader==2.0.0rc5+sodex.3"]\n')
    current = "Requires NautilusTrader `2.0.0rc5+sodex.3` and toolkit `0.1.0rc99`."
    requested = {
        "pending": "The toolkit version is pending registration.",
        "stale": current.replace("rc99", "rc98"),
        "wrong_engine": current.replace("sodex.3", "sodex.2"),
        "wrong_section": "Read previous notes.",
        "duplicate": current + "\n" + current,
    }.get(problem, current)
    (tmp_path / "CHANGELOG.md").write_text(
        f"## [{VERSION}] - Unreleased\n{requested}\n\n## [0.8.0]\n{current}\n"
    )
    dist = tmp_path / "dist"
    dist.mkdir()
    distributions(dist, VERSION, VERSION)
    if problem != "no_manifest":
        (dist / "toolkit-authority.json").write_text('{"candidate_version":"0.1.0rc99"}')
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/check_release_version.py"),
            "--ref",
            REF,
            "--image-tag",
            TAG,
            "--dist",
            "dist",
        ],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == (0 if problem == "valid" else 2), result
    if problem != "valid":
        assert not result.stdout and "release version refused" in result.stderr
