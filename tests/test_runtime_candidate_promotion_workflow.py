"""The promotion workflow: who may run it, what it verifies, and in which order."""

from __future__ import annotations

import pytest

from custos.contracts.runtime_candidate_receipts import DEPLOYED, PROMOTION, SELF
from tests.workflow_shape import ROOT, Workflow, option

ISSUER = "https://token.actions.githubusercontent.com"


@pytest.fixture(scope="module")
def workflow() -> Workflow:
    return Workflow("promote-runtime-candidate.yml")


def test_it_is_the_workflow_that_the_contract_names(workflow: Workflow) -> None:
    assert workflow.path.relative_to(ROOT).as_posix() == PROMOTION.workflow
    assert workflow.job["environment"] == PROMOTION.environment
    assert workflow.job["env"]["PROMOTION_IDENTITY"] == PROMOTION.workflow_identity
    assert workflow.job["env"]["ISSUER"] == ISSUER


def test_it_runs_by_hand_on_main_on_a_hosted_machine(workflow: Workflow) -> None:
    assert list(workflow.triggers) == ["workflow_dispatch"]
    assert list(workflow.triggers["workflow_dispatch"]["inputs"]) == ["candidate"]
    assert workflow.job["if"] == (
        "github.repository == 'the-alephain-guild/custos' && github.ref == 'refs/heads/main'"
    )
    assert workflow.job["runs-on"] == "ubuntu-24.04"
    assert workflow.value["concurrency"]["cancel-in-progress"] is False


def test_it_can_change_nothing(workflow: Workflow) -> None:
    assert workflow.value["permissions"] == {
        "contents": "read",
        "actions": "read",
        "pull-requests": "read",
        "id-token": "write",
    }
    assert "permissions" not in workflow.job
    assert all(
        row[:5] == ["docker", "buildx", "imagetools", "inspect", "--raw"]
        for row in workflow.commands("docker")
    )
    signing = {row[1] for row in workflow.commands("cosign")}
    assert signing == {"verify", "verify-blob", "sign-blob"}
    assert not workflow.commands("git", "push")


def test_every_step_is_pinned_and_takes_values_from_its_environment(workflow: Workflow) -> None:
    workflow.require_safe_steps()
    checkout = workflow.steps[0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"] == {"fetch-depth": 0, "persist-credentials": False}
    # The candidate is named by the input. Nothing else about it is.
    assert workflow.text.count("inputs.candidate") == 3


def test_the_steps_are_in_order(workflow: Workflow) -> None:
    order = [
        workflow.at("scripts.runtime_candidate_inputs"),
        workflow.at("git fetch --no-tags origin refs/heads/main"),
        workflow.at("verify crucible-acceptance"),
        workflow.at('index-before.json"\n'),
        workflow.at("scripts.runtime_acceptance_approval"),
        workflow.at('> "$RUNNER_TEMP/index-after.json'),
        workflow.at("runtime_candidate_promote write"),
        workflow.at("cosign sign-blob"),
    ]
    assert order == sorted(order)
    assert workflow.at("runtime_candidate_promote check") == order[-1]
    assert "actions/upload-artifact@" in workflow.steps[order[-1] + 1]["uses"]
    assert len(workflow.steps) == order[-1] + 2


def test_both_acceptances_are_verified_with_their_own_identity(workflow: Workflow) -> None:
    calls = {call[1]: call[2:] for call in workflow.commands("verify")}
    assert calls == {
        "crucible-acceptance": [DEPLOYED.repository, DEPLOYED.workflow],
        "custos-acceptance": [SELF.repository, SELF.workflow],
    }
    (command,) = [
        row for row in workflow.commands("cosign", "verify-blob") if "$RECEIPTS/$1.json" in row
    ]
    assert option(command, "--bundle") == "$RECEIPTS/$1.sigstore.json"
    assert option(command, "--certificate-identity") == "https://github.com/$2/$3@refs/heads/main"
    assert option(command, "--certificate-oidc-issuer") == "$ISSUER"
    assert option(command, "--certificate-github-workflow-repository") == "$2"
    assert option(command, "--certificate-github-workflow-ref") == "refs/heads/main"
    assert option(command, "--certificate-github-workflow-trigger") == "workflow_dispatch"


def test_the_image_is_verified_twice_against_the_commit_that_built_it(workflow: Workflow) -> None:
    commands = workflow.commands("cosign", "verify")
    assert len(commands) == 2
    for command, when in zip(commands, ("before", "after"), strict=True):
        assert option(command, "--certificate-identity") == "$BUILD_IDENTITY"
        assert option(command, "--certificate-oidc-issuer") == "$ISSUER"
        assert option(command, "--certificate-github-workflow-repository") == SELF.repository
        assert option(command, "--certificate-github-workflow-ref") == "$SOURCE_REF"
        assert option(command, "--certificate-github-workflow-sha") == "$SOURCE_REVISION"
        assert option(command, "--certificate-github-workflow-trigger") == "$BUILD_TRIGGER"
        assert command[-3:] == ["$REFERENCE", ">", f"$RUNNER_TEMP/signature-{when}.json"]
        (index,) = [row for row in workflow.commands("docker") if when in row[-1]]
        assert index[:5] == ["docker", "buildx", "imagetools", "inspect", "--raw"]
        assert index[5:] == ["$REFERENCE", ">", f"$RUNNER_TEMP/index-{when}.json"]
    outputs = {
        "REFERENCE": "reference",
        "SOURCE_REVISION": "source_revision",
        "SOURCE_REF": "source_ref",
        "BUILD_IDENTITY": "build_identity",
        "BUILD_TRIGGER": "build_trigger",
    }
    for step in workflow.steps:
        if "docker buildx" in step.get("run", ""):
            assert step["env"] == {
                name: f"${{{{ steps.inputs.outputs.{output} }}}}"
                for name, output in outputs.items()
            }


def test_the_approval_is_of_this_environment(workflow: Workflow) -> None:
    (command,) = [
        row
        for row in workflow.commands("uv", "run")
        if "scripts.runtime_acceptance_approval" in row
    ]
    assert option(command, "--environment") == PROMOTION.environment
    assert option(command, "--declaration") == "$DECLARATION"


def test_the_promotion_is_signed_for_the_runner_and_verified_twice(workflow: Workflow) -> None:
    (sign,) = workflow.commands("cosign", "sign-blob")
    assert sign[2:] == [
        "--yes",
        "--use-signing-config=false",
        "--bundle",
        "$bundle",
        "$promotion",
    ]
    (verify,) = [
        row for row in workflow.commands("cosign", "verify-blob") if row[-1] == "$promotion"
    ]
    assert option(verify, "--certificate-identity") == "$PROMOTION_IDENTITY"
    assert option(verify, "--certificate-github-workflow-sha") == "$GITHUB_SHA"
    assert option(verify, "--certificate-github-workflow-trigger") == "workflow_dispatch"
    text = workflow.steps[workflow.at("cosign sign-blob")]["run"]
    assert text.index("sign-blob") < text.index("verify-blob") < text.index("promote check")
