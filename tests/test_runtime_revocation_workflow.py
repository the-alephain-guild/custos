"""The revocation workflow: what starts it, what it may do, and in which order."""

from __future__ import annotations

import pytest

from custos.core import signed_admission as revocation
from tests.workflow_shape import ROOT, Workflow, option


@pytest.fixture(scope="module")
def workflow() -> Workflow:
    return Workflow("revoke-runtime-admission.yml")


def _script(workflow: Workflow, command: str) -> list[str]:
    """The call of the script, without the start that all of them share."""
    start = ["uv", "run", "--no-sync", "python", "-m", "scripts.runtime_revocation_list"]
    (found,) = [row for row in workflow.commands(*start) if row[len(start)] == command]
    return found[len(start) + 1 :]


def test_it_is_the_only_signer_that_the_check_accepts(workflow: Workflow) -> None:
    assert workflow.path.relative_to(ROOT).as_posix() == revocation.REVOCATION_WORKFLOW
    assert workflow.job["env"] == {
        "ISSUER": revocation.GITHUB_ISSUER,
        "REVOCATION_IDENTITY": revocation.REVOCATION_IDENTITY,
    }
    assert set(workflow.triggers) == set(revocation.REVOCATION_TRIGGERS)


def test_it_runs_by_hand_or_daily_and_takes_no_input(workflow: Workflow) -> None:
    assert workflow.triggers["workflow_dispatch"] is None
    ((name, cron),) = workflow.triggers["schedule"][0].items()
    minute, hour, *days = cron.split()
    assert name == "cron"
    assert minute.isdecimal()
    assert hour.isdecimal()
    assert days == ["*", "*", "*"]
    assert len(workflow.triggers["schedule"]) == 1
    assert "inputs." not in workflow.text


def test_it_runs_on_main_on_a_hosted_machine_one_at_a_time(workflow: Workflow) -> None:
    assert workflow.job["if"] == (
        "github.repository == 'the-alephain-guild/custos' && github.ref == 'refs/heads/main'"
    )
    assert workflow.job["runs-on"] == "ubuntu-24.04"
    assert workflow.job["environment"] == "v1-team-runtime-revocation"
    assert workflow.value["concurrency"] == {
        "group": "runtime-revocation-list",
        "cancel-in-progress": False,
    }


def test_it_can_sign_and_write_packages_and_nothing_else(workflow: Workflow) -> None:
    assert workflow.value["permissions"] == {
        "contents": "read",
        "packages": "write",
        "id-token": "write",
    }
    assert "permissions" not in workflow.job
    assert "secrets." not in workflow.text
    assert {row[1] for row in workflow.commands("cosign")} == {"sign-blob", "verify-blob"}
    assert not workflow.commands("docker")
    assert [row[1] for row in workflow.commands("git")] == ["fetch"]
    holders = [step["name"] for step in workflow.steps if "GITHUB_TOKEN" in step.get("env", {})]
    assert holders == [
        "Write the list from the entries on main",
        "Publish the list and read it back by digest",
    ]


def test_every_step_is_pinned_and_no_failure_is_passed_over(workflow: Workflow) -> None:
    workflow.require_safe_steps()
    assert workflow.steps[0]["with"] == {"fetch-depth": 0, "persist-credentials": False}
    for step in workflow.steps:
        assert "if" not in step
        assert "continue-on-error" not in step


def test_the_list_is_checked_and_kept_before_it_is_published(workflow: Workflow) -> None:
    order = [
        workflow.at("git fetch --no-tags origin refs/heads/main:refs/remotes/origin/main"),
        workflow.at("runtime_revocation_list write"),
        workflow.at("cosign sign-blob"),
        workflow.at("runtime_revocation_list publish"),
    ]
    assert order == sorted(order)
    assert order[-1] == len(workflow.steps) - 1
    kept = workflow.steps[order[-1] - 1]
    assert kept["uses"].startswith("actions/upload-artifact@")
    assert kept["with"]["path"].splitlines() == [
        "${{ runner.temp }}/runtime-revocations.json",
        "${{ runner.temp }}/runtime-revocations.sigstore.json",
    ]
    assert workflow.at("runtime_revocation_list check") == order[2]
    text = workflow.steps[order[2]]["run"]
    assert text.index("sign-blob") < text.index("verify-blob") < text.index("list check")


def test_it_is_signed_for_the_runner_and_verified_as_this_run(workflow: Workflow) -> None:
    (sign,) = workflow.commands("cosign", "sign-blob")
    assert sign[2:] == ["--yes", "--use-signing-config=false", "--bundle", "$bundle", "$list"]
    (verify,) = workflow.commands("cosign", "verify-blob")
    assert verify[-1] == "$list"
    assert option(verify, "--bundle") == "$bundle"
    assert option(verify, "--certificate-identity") == "$REVOCATION_IDENTITY"
    assert option(verify, "--certificate-oidc-issuer") == "$ISSUER"
    assert option(verify, "--certificate-github-workflow-repository") == "$GITHUB_REPOSITORY"
    assert option(verify, "--certificate-github-workflow-ref") == "refs/heads/main"
    assert option(verify, "--certificate-github-workflow-sha") == "$GITHUB_SHA"
    assert option(verify, "--certificate-github-workflow-trigger") == "$GITHUB_EVENT_NAME"


def test_one_pair_of_files_goes_through_every_step(workflow: Workflow) -> None:
    files = {
        "list": "$RUNNER_TEMP/runtime-revocations.json",
        "bundle": "$RUNNER_TEMP/runtime-revocations.sigstore.json",
    }
    text = workflow.steps[workflow.at("cosign sign-blob")]["run"]
    assert all(f'{name}="{path}"\n' in text for name, path in files.items())
    assert _script(workflow, "write") == ["--output", files["list"]]
    assert _script(workflow, "check") == ["--list", "$list", "--bundle", "$bundle"]
    assert _script(workflow, "publish") == ["--list", files["list"], "--bundle", files["bundle"]]
