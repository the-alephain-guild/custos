"""The acceptance workflow checks the source first, runs it all, and signs last."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from custos.contracts.runtime_candidate_receipts import SELF
from tests.test_main_ancestry import commit, git
from tests.workflow_shape import ROOT, Workflow, option

NAME = "accept-runtime-candidate.yml"
VERIFY = ROOT / "scripts/verify_runtime_candidate_source.sh"


class Job(Workflow):
    """One job of a workflow that has several."""

    def __init__(self, name: str) -> None:
        self.path = ROOT / ".github/workflows" / NAME
        self.text = self.path.read_text(encoding="utf-8")
        self.value = yaml.safe_load(self.text)
        self.triggers = self.value[True]
        self.job_name, self.job = name, self.value["jobs"][name]
        self.steps: list[dict[str, Any]] = self.job["steps"]

    def step(self, text: str) -> dict[str, Any]:
        return self.steps[self.at(text)]

    def checkout(self) -> dict[str, Any]:
        (found,) = [step for step in self.steps if "actions/checkout@" in step.get("uses", "")]
        return found["with"]


CANDIDATE, ACCEPT, SIGN = Job("candidate"), Job("accept"), Job("sign")
JOBS = (CANDIDATE, ACCEPT, SIGN)


def test_only_a_person_on_main_starts_it_for_one_candidate() -> None:
    assert set(CANDIDATE.triggers) == {"workflow_dispatch"}
    assert set(CANDIDATE.triggers["workflow_dispatch"]["inputs"]) == {"candidate"}
    assert "github.ref == 'refs/heads/main'" in CANDIDATE.job["if"]
    assert list(CANDIDATE.value["jobs"]) == ["candidate", "accept", "sign"]
    assert ACCEPT.job["needs"] == "candidate" and SIGN.job["needs"] == ["candidate", "accept"]
    # A job that needs a failed job is skipped only while it has no condition of its own.
    assert "if" not in ACCEPT.job and "if" not in SIGN.job
    assert SELF.workflow.endswith("/" + NAME)


def test_every_step_is_pinned_and_takes_no_expression_as_shell() -> None:
    for job in JOBS:
        job.require_safe_steps()
        assert not any("continue-on-error" in step for step in job.steps)
        assert "continue-on-error" not in job.job


def test_only_the_protected_job_can_sign() -> None:
    assert CANDIDATE.value["permissions"] == {}
    assert "id-token" not in CANDIDATE.job["permissions"] | ACCEPT.job["permissions"]
    assert "environment" not in CANDIDATE.job and "environment" not in ACCEPT.job
    assert SIGN.job["environment"] == SELF.environment
    assert SIGN.job["permissions"] == {
        "contents": "read",
        "actions": "read",
        "pull-requests": "read",
        "id-token": "write",
    }
    assert "write" not in {*CANDIDATE.job["permissions"].values()} | {
        *ACCEPT.job["permissions"].values()
    }
    assert "secrets." not in CANDIDATE.text


def test_the_source_is_verified_with_full_history_before_anything_uses_it() -> None:
    for job in (CANDIDATE, SIGN):
        assert job.checkout()["fetch-depth"] == 0 and "ref" not in job.checkout()
        step = job.step("scripts/verify_runtime_candidate_source.sh")
        assert set(step["env"]) == {
            "SOURCE_REVISION",
            "SOURCE_REF",
            "REFERENCE",
            "BUILD_IDENTITY",
            "BUILD_TRIGGER",
        }
        for name, value in step["env"].items():
            assert value.endswith(f".outputs.{name.lower()} }}}}")
    verified = CANDIDATE.at("scripts/verify_runtime_candidate_source.sh")
    assert CANDIDATE.at("scripts.runtime_candidate_inputs") < verified
    assert verified < CANDIDATE.at("runtime_candidate_observe.py image")
    assert verified < CANDIDATE.at("runtime_candidate_observe.py fixtures")


def test_the_receipt_is_written_and_signed_only_after_the_approval_and_the_checks() -> None:
    order = [
        SIGN.at("scripts/verify_runtime_candidate_source.sh"),
        SIGN.at("scripts.runtime_acceptance_approval"),
        SIGN.at("runtime_acceptance_receipt write"),
        SIGN.at("cosign sign-blob"),
    ]
    assert order == sorted(order)
    (approval,) = SIGN.commands("uv", "run", "--no-sync", "python", "-m")[:1]
    assert option(approval, "--environment") == SELF.environment
    (signed,) = SIGN.commands("cosign", "sign-blob")
    assert "--use-signing-config=false" in signed
    run = SIGN.step("cosign sign-blob")["run"]
    assert run.index("sign-blob") < run.index("runtime_acceptance_receipt check")
    for job in (CANDIDATE, ACCEPT):
        assert not job.commands("cosign", "sign-blob") and not job.commands("cosign", "sign")


def test_both_platforms_run_the_candidates_own_program_without_the_runner() -> None:
    rows = ACCEPT.job["strategy"]["matrix"]["include"]
    assert {row["platform"]: row["runner"] for row in rows} == {
        "linux-amd64": "ubuntu-24.04",
        "linux-arm64": "ubuntu-24.04-arm",
    }
    assert ACCEPT.checkout()["ref"] == "${{ needs.candidate.outputs.source_revision }}"
    ((*sync,),) = ACCEPT.commands("uv", "sync")
    assert "--frozen" in sync and "--no-install-workspace" in sync
    (run,) = ACCEPT.commands("uv", "run")
    assert option(run, "--image") == "$REFERENCE" and "--only" not in run
    step = ACCEPT.step("acceptance.runtime")
    assert step["env"]["REFERENCE"] == "${{ needs.candidate.outputs.reference }}"
    assert re.fullmatch(r"nats@sha256:[0-9a-f]{64}", ACCEPT.value["env"]["BROKER_IMAGE"])


def test_a_result_is_kept_from_every_run_and_all_of_them_reach_the_receipt() -> None:
    (upload,) = [step for step in ACCEPT.steps if "upload-artifact" in step.get("uses", "")]
    assert upload["if"] == "always()" and upload["with"]["if-no-files-found"] == "error"
    (write,) = [
        command
        for command in SIGN.commands("uv", "run")
        if "scripts.runtime_acceptance_receipt" in command and "write" in command
    ]
    given = [write[i + 1] for i, word in enumerate(write) if word == "--result"]
    assert [Path(path).name for path in given] == [
        "result-linux-amd64.json",
        "result-linux-arm64.json",
    ]
    # The receipt names these files, so they leave the run together with it.
    (upload,) = [step for step in SIGN.steps if "upload-artifact" in step.get("uses", "")]
    assert upload["with"]["path"] == "${{ runner.temp }}/receipt"
    assert all(path.startswith("$receipt/") for path in given)


def test_nothing_is_built_pushed_or_retagged() -> None:
    text = "\n".join(step.get("run", "") for job in JOBS for step in job.steps)
    for word in ("docker build", "docker push", "docker tag", "buildx", "cosign copy", "git push"):
        assert word not in text


def test_fixtures_need_their_owners_signature() -> None:
    (verify,) = CANDIDATE.commands("cosign", "verify-blob")
    assert option(verify, "--certificate-identity") == (
        "https://github.com/tesseract-trading-ltd/crucible-rust/"
        ".github/workflows/publish-runtime-acceptance-fixtures.yml@refs/heads/main"
    )
    run = CANDIDATE.step("cosign verify-blob")["run"]
    assert run.index("verify-blob") < run.index("GITHUB_OUTPUT")


def test_the_fixture_set_is_never_kept_as_a_public_artifact() -> None:
    uploads = {
        step["with"]["name"]: step["with"]["path"]
        for job in JOBS
        for step in job.steps
        if "upload-artifact" in step.get("uses", "")
    }
    assert set(uploads) == {"observed", "result-${{ matrix.platform }}", "custos-acceptance"}
    assert not any("fixtures" in path or path.endswith("temp }}") for path in uploads.values())
    # Each platform reads the digest whose signature the first job verified.
    fetch = ACCEPT.step("runtime_candidate_observe.py fixtures")
    assert fetch["env"]["FIXTURE_REFERENCE"].endswith("outputs.fixture_reference }}")
    (run,) = ACCEPT.commands("uv", "run")
    assert option(run, "--fixture-digest") == "$FIXTURE_DIGEST"


# The shared source check, against a real repository and a stand-in for Cosign -----------

COSIGN = """#!/bin/sh
printf '%s\\n' "$@" > "$COSIGN_CALL"
exit "${COSIGN_EXIT:-0}"
"""


class Source:
    def __init__(self, root: Path) -> None:
        self.origin, self.clone, self.call = root / "origin", root / "clone", root / "call"
        self.bin = root / "bin"
        self.origin.mkdir()
        git(self.origin, "init", "--quiet", "--initial-branch=main")
        git(self.origin, "config", "user.name", "Fixture")
        git(self.origin, "config", "user.email", "fixture@example.invalid")
        self.first = commit(self.origin, "first")
        git(self.origin, "tag", "v1.2.3")
        self.second = commit(self.origin, "second")
        git(root, "clone", "--quiet", str(self.origin), str(self.clone))
        (self.clone / "scripts").mkdir()
        checker = ROOT / "scripts/check_main_ancestry.py"
        (self.clone / "scripts/check_main_ancestry.py").write_bytes(checker.read_bytes())
        self.bin.mkdir()
        (self.bin / "cosign").write_text(COSIGN)
        (self.bin / "cosign").chmod(0o755)

    def verify(self, **changes: str) -> int:
        environment = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "COSIGN_CALL": str(self.call),
            "SOURCE_REVISION": self.first,
            "SOURCE_REF": "refs/tags/v1.2.3",
            "REFERENCE": "ghcr.io/the-alephain-guild/custos@sha256:" + "1" * 64,
            "BUILD_IDENTITY": "https://github.com/the-alephain-guild/custos/"
            ".github/workflows/release.yml@refs/tags/v1.2.3",
            "BUILD_TRIGGER": "push",
            **changes,
        }
        return subprocess.run(
            ["bash", str(VERIFY)], cwd=self.clone, env=environment, capture_output=True, check=False
        ).returncode


@pytest.fixture
def source(tmp_path: Path) -> Source:
    return Source(tmp_path)


def test_the_build_signature_is_bound_to_the_exact_commit_and_ref(source: Source) -> None:
    assert source.verify() == 0
    call = source.call.read_text().splitlines()
    assert option(call, "--certificate-github-workflow-sha") == source.first
    assert option(call, "--certificate-github-workflow-ref") == "refs/tags/v1.2.3"
    assert option(call, "--certificate-github-workflow-trigger") == "push"
    assert option(call, "--certificate-identity").endswith("release.yml@refs/tags/v1.2.3")
    assert option(call, "--certificate-oidc-issuer") == (
        "https://token.actions.githubusercontent.com"
    )
    assert call[-1].endswith("@sha256:" + "1" * 64)
    assert "--certificate-identity-regexp" not in call
    assert source.verify(SOURCE_REVISION=source.second, SOURCE_REF="refs/heads/main") == 0


def test_a_failed_signature_stops_the_check(source: Source) -> None:
    assert source.verify(COSIGN_EXIT="1") != 0


def test_a_moved_tag_stops_before_the_signature(source: Source) -> None:
    git(source.origin, "tag", "--force", "v1.2.3", source.second)
    assert source.verify() != 0
    assert not source.call.exists()


def test_a_commit_outside_main_stops_before_the_signature(source: Source) -> None:
    git(source.origin, "checkout", "--quiet", "-b", "side", source.first)
    aside = commit(source.origin, "aside")
    git(source.origin, "tag", "v1.2.4")
    assert source.verify(SOURCE_REVISION=aside, SOURCE_REF="refs/tags/v1.2.4") != 0
    assert not source.call.exists()


@pytest.mark.parametrize("name", ["SOURCE_REVISION", "SOURCE_REF", "REFERENCE", "BUILD_IDENTITY"])
def test_a_missing_value_stops_the_check(source: Source, name: str) -> None:
    assert source.verify(**{name: ""}) != 0
    assert not source.call.exists()
