"""The release tools take dispatch inputs as data and run from protected source."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts.toolkit_rc_promote import PREREQUISITE_PATHS

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
VALID = {
    "CANDIDATE_VERSION": "0.1.0rc12",
    "SOURCE_COMMIT": "a" * 40,
    "MANIFEST_DIGEST": "sha256:" + "b" * 64,
}


def job(name: str) -> dict:
    contents = (WORKFLOWS / f"{name}.yml").read_text(encoding="utf-8")
    (result,) = yaml.load(contents, Loader=yaml.BaseLoader)["jobs"].values()
    return result


def run_step(body: str, directory: Path, **values: str) -> int:
    return subprocess.run(
        ["bash", "-c", body],
        cwd=directory,
        env={"PATH": os.environ["PATH"], "HOME": str(directory), **values},
        check=False,
        capture_output=True,
    ).returncode


@pytest.mark.parametrize(
    "name", ["release-toolkit-rc", "promote-toolkit-rc", "toolkit-rc-reproducibility"]
)
def test_dispatch_is_checked_before_checkout_and_never_expanded_as_shell(
    name: str, tmp_path: Path
) -> None:
    release = job(name)
    steps = release["steps"]
    assert release["env"]["CANDIDATE_VERSION"] == "${{ inputs.candidate_version }}"
    assert "CUSTOS_TOOLKIT_OCI_TOKEN" not in release["env"]
    assert all("${{ inputs." not in step.get("run", "") for step in steps)
    for step in steps:
        if "run" in step:
            subprocess.run(["bash", "-n"], input=step["run"], text=True, check=True)
    check = steps[0]["run"]
    assert run_step(check, tmp_path, **VALID) == 0
    for invalid in ("", "0.1.0rc0", "0.1.0rc1 ", "0.1.0rc2\n", "v1.2.3"):
        assert run_step(check, tmp_path, **(VALID | {"CANDIDATE_VERSION": invalid})) != 0
    tokens = [step for step in steps if "CUSTOS_TOOLKIT_OCI_TOKEN" in step.get("env", {})]
    if name == "toolkit-rc-reproducibility":
        assert not tokens
    else:
        assert "github.ref == 'refs/heads/main'" in release["if"]
        (use,) = tokens
        assert use["env"]["CUSTOS_TOOLKIT_OCI_TOKEN"] == "${{ github.token }}"
        module = "toolkit_rc_promote" if name == "promote-toolkit-rc" else "toolkit_rc_publish"
        assert f"python -m scripts.{module}" in use["run"]
        assert use["run"].index('test -n "$CUSTOS_TOOLKIT_OCI_TOKEN"') < use["run"].index(module)


def test_promotion_input_shapes(tmp_path: Path) -> None:
    release = job("promote-toolkit-rc")
    for key in ("SOURCE_COMMIT", "MANIFEST_DIGEST"):
        assert release["env"][key] == "${{ inputs." + key.lower() + " }}"
        for invalid in ("main", "bad", VALID[key][:-1], VALID[key] + "0"):
            assert run_step(release["steps"][0]["run"], tmp_path, **(VALID | {key: invalid})) != 0


def test_verifier_reads_only_prior_evidence_from_an_ancestor(tmp_path: Path) -> None:
    steps = job("promote-toolkit-rc")["steps"]
    checkout = steps[1]["with"]
    assert checkout["ref"] == "${{ github.sha }}"
    assert checkout["fetch-depth"] == "0"
    assert checkout["persist-credentials"] == "false"
    check = steps[2]["run"]
    proof = next(s["run"] for s in steps if "scripts.toolkit_rc_promote" in s.get("run", ""))
    assert '--repository-root "$RUNNER_TEMP/published-source"' in proof
    assert '--expected-source-commit "$SOURCE_COMMIT"' in proof
    assert '--manifest-digest "$MANIFEST_DIGEST"' in proof
    repo = tmp_path / "fixture"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
            cwd=repo,
            text=True,
            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        ).strip()

    git("init", "-q", "-b", "main")
    for path in PREREQUISITE_PATHS:
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text("published", encoding="utf-8")
    git("add", "--", *map(str, PREREQUISITE_PATHS))
    git("commit", "-qm", "published")
    published = git("rev-parse", "HEAD")
    (repo / PREREQUISITE_PATHS[0]).write_text("later", encoding="utf-8")
    git("commit", "-qam", "later")
    current = git("rev-parse", "HEAD")
    unrelated = git("commit-tree", "HEAD^{tree}", "-m", "unrelated")

    def verify(commit: str, revision: str = current) -> int:
        return run_step(
            check, repo, SOURCE_COMMIT=commit, GITHUB_SHA=revision, RUNNER_TEMP=str(tmp_path)
        )

    assert verify(unrelated) != 0
    assert verify(published, published) != 0
    directory = tmp_path / "published-source"
    assert not directory.exists()
    assert verify(published) == 0
    files = {path.relative_to(directory) for path in directory.rglob("*") if path.is_file()}
    assert files == set(PREREQUISITE_PATHS)
    assert all((directory / path).read_text() == "published" for path in files)
    assert git("rev-parse", "HEAD") == current
    assert (repo / PREREQUISITE_PATHS[0]).read_text() == "later"
