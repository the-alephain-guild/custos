"""A self-acceptance exists only when every piece of evidence supports it."""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from acceptance.runtime import results
from acceptance.runtime.matrix import DEFERRED
from custos.contracts.runtime_admission_inputs import InputError
from custos.contracts.runtime_candidate_receipts import parse_acceptance, parse_promotion
from scripts import generate_runtime_admission_vectors as cases
from scripts import runtime_acceptance_receipt as subject
from scripts import runtime_candidate_promote as promotion
from tests import runtime_candidate_fixture as candidates
from tests.runtime_acceptance_result import result
from tests.signed_file_fixture import Authority, workflow_run

ENVIRONMENT = {
    "GITHUB_REPOSITORY": "the-alephain-guild/custos",
    "GITHUB_REF": "refs/heads/main",
    "GITHUB_EVENT_NAME": "workflow_dispatch",
    "GITHUB_WORKFLOW_REF": "the-alephain-guild/custos/"
    ".github/workflows/accept-runtime-candidate.yml@refs/heads/main",
    "RUNNER_ENVIRONMENT": "github-hosted",
    "GITHUB_SHA": "4" * 40,
    "GITHUB_RUN_ID": "77",
    "GITHUB_RUN_ATTEMPT": "2",
}
RUN = {"revision": "4" * 40, "run_id": "77", "run_attempt": 2}
NOW = datetime(2026, 9, 29, 0, 0, 5, tzinfo=UTC)
DECLARATION: dict[str, Any] = json.loads(cases.declarations()[0]["document_utf8"])


class Evidence:
    """Change any document, then call `build`."""

    def __init__(self) -> None:
        self.declaration = copy.deepcopy(DECLARATION)
        self.observed = copy.deepcopy(cases.tested()["observed"])
        arm64 = copy.deepcopy(self.observed["platforms"][0])
        arm64.update(platform="linux/arm64", manifest_digest="sha256:" + "8" * 64)
        self.observed["platforms"].append(arm64)
        self.results = [
            result(self.declaration, platform) for platform in ("linux/amd64", "linux/arm64")
        ]
        self.approval: Any = cases.approval("environment_review")
        self.now = NOW

    def documents(self) -> dict[str, Any]:
        return {
            "declaration": json.dumps(self.declaration).encode(),
            "observation": json.dumps(self.observed).encode(),
            "result_files": [results.render(document) for document in self.results],
            "approval": json.dumps(self.approval).encode(),
        }

    def build(self) -> bytes:
        return subject.build(**self.documents(), **RUN, now=self.now)


def test_the_receipt_states_only_what_the_evidence_holds() -> None:
    evidence = Evidence()
    documents = evidence.documents()
    receipt = parse_acceptance(evidence.build(), "receipt_b").value
    assert receipt["deferred_to_gate"] == list(DEFERRED)
    assert receipt["observed"] == evidence.observed
    assert receipt["approval"] == evidence.approval
    assert receipt["accepted_at"] == "2026-09-29T00:00:05Z"
    assert receipt["expires_at"] == "2026-10-29T00:00:05Z"
    assert receipt["issuer"]["run_id"] == "77" and receipt["issuer"]["run_attempt"] == 2
    for name in ("candidate", "target_runtime", "acceptance_run_id"):
        assert receipt[name] == evidence.declaration[name]
    held = {
        hashlib.sha256(raw).hexdigest(): len(raw)
        for raw in (documents["observation"], *documents["result_files"])
    }
    stated = {row["sha256"]: row["size_bytes"] for row in receipt["evidence"]["receipts"]}
    assert stated == held
    assert [row["path"] for row in receipt["evidence"]["receipts"]] == [
        "observed.json",
        "result-linux-amd64.json",
        "result-linux-arm64.json",
    ]
    commands = receipt["evidence"]["commands"]
    assert [row["output_sha256"] for row in commands] == [
        hashlib.sha256(raw).hexdigest() for raw in documents["result_files"]
    ]
    assert all(DECLARATION["candidate"]["digest"] in row["command"] for row in commands)


def test_a_platform_may_be_tested_without_being_claimed() -> None:
    evidence = Evidence()
    assert evidence.declaration["target_runtime"]["platforms"] == ["linux/amd64"]
    evidence.build()
    evidence.results = evidence.results[1:]
    with pytest.raises(subject.ReceiptRefused, match="the declaration needs"):
        evidence.build()


def _failed(evidence: Evidence) -> None:
    # Also on the platform that nobody claims.
    evidence.results[1]["scenarios"][2].update(status="failed", failure="x")


def _dropped(evidence: Evidence) -> None:
    evidence.results[0]["scenarios"].pop()


def _in(name: str, field: str, value: Any) -> Any:
    def change(evidence: Evidence) -> None:
        evidence.results[0][name][field] = value

    return change


def _runtime(field: str, value: str) -> Any:
    def change(evidence: Evidence) -> None:
        evidence.results[0]["declared"]["runtime"][field] = value

    return change


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (_failed, "scenarios did not pass"),
        (_dropped, "scenarios are missing"),
        (lambda e: e.results.append(e.results[0]), "has two results"),
        (lambda e: e.results.clear(), "the declaration needs"),
        (lambda e: e.results[0].update(acceptance_run_id="another"), "acceptance run"),
        (_in("candidate", "index_digest", "sha256:" + "0" * 64), "index digest"),
        (_in("candidate", "source_revision", "0" * 40), "source revision"),
        (_in("candidate", "image", "ghcr.io/the-alephain-guild/custos:v1"), "image"),
        (_in("candidate", "platform", "linux/riscv64"), "tested but not observed"),
        (_in("fixture_set", "digest", "sha256:" + "0" * 64), "fixture set"),
        (_in("fixture_set", "profile", "local_test"), "fixture profile"),
        (_in("declared", "capability_contract_digest", "0" * 64), "capability contract"),
        (_runtime("engine", "other"), "declared runtime"),
        (_runtime("engine_version", "0"), "declared runtime"),
        (_runtime("image_digest", "sha256:" + "0" * 64), "declared runtime"),
        (_runtime("source_revision", "0" * 40), "declared runtime"),
        (lambda e: setattr(e, "now", NOW - timedelta(days=1)), "ends after the receipt"),
    ],
)
def test_evidence_of_something_else_makes_no_receipt(change: Any, message: str) -> None:
    evidence = Evidence()
    change(evidence)
    with pytest.raises(ValueError, match=message):
        evidence.build()


def test_the_observed_image_and_the_approval_go_through_the_contract() -> None:
    for change in (
        lambda e: e.observed.update(index_digest="sha256:" + "0" * 64),
        lambda e: e.observed["platforms"][0].update(revision_label="0" * 40),
        lambda e: e.observed["platforms"][0].update(source_revision_file="0" * 40),
        lambda e: e.approval.update(approvers=[]),
        lambda e: e.approval.update(mechanism="pull_request_review"),
        lambda e: e.approval.pop("policy_sha256"),
        lambda e: setattr(e, "approval", None),
        lambda e: e.declaration.pop("fixture_set"),
    ):
        evidence = Evidence()
        change(evidence)
        with pytest.raises(InputError):
            evidence.build()


# The command and the signature ---------------------------------------------------------


def _arguments(evidence: Evidence, root: Path) -> list[str]:
    documents = evidence.documents()
    names = {"declaration": "declaration", "observation": "observed", "approval": "approval"}
    arguments = ["write", "--receipt", str(root / "receipt.json")]
    for name, option in names.items():
        (root / option).write_bytes(documents[name])
        arguments += [f"--{option}", str(root / option)]
    for number, raw in enumerate(documents["result_files"]):
        (root / f"result{number}").write_bytes(raw)
        arguments += ["--result", str(root / f"result{number}")]
    return arguments


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name, value in ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


def test_the_command_writes_once_and_signature_checks_bind_the_run(
    github: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    arguments = _arguments(Evidence(), tmp_path)
    assert subject.main(arguments) == 0
    assert subject.main(arguments) == 2, "an existing receipt is never replaced"
    authority, receipt = Authority(), tmp_path / "receipt.json"
    github.setattr(subject, "production_trusted_root", lambda: authority.trusted_root)
    run = workflow_run("the-alephain-guild/custos", "accept-runtime-candidate.yml")
    bundle = tmp_path / "bundle.json"
    signed = ["check", "--receipt", str(receipt), "--bundle", str(bundle)]
    bundle.write_bytes(authority.sign(receipt.read_bytes(), run))
    assert subject.main(signed) == 0
    for change in (
        {"revision": "5" * 40},
        {"runner_environment": "self-hosted"},
        {"trigger": "push"},
        {"source_ref": "refs/heads/other"},
        {"repository": "https://github.com/someone/custos"},
        {"identity": run["identity"].replace("accept", "other")},
    ):
        bundle.write_bytes(authority.sign(receipt.read_bytes(), {**run, **change}))
        assert subject.main(signed) == 2, change
    bundle.write_bytes(authority.sign(b"another file", run))
    assert subject.main(signed) == 2


@pytest.mark.parametrize("name", [*list(ENVIRONMENT)[:6], "GITHUB_RUN_ID"])
def test_a_run_that_is_not_the_signing_workflow_writes_nothing(
    name: str, github: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    github.delenv(name)
    assert subject.main(_arguments(Evidence(), tmp_path)) == 2
    assert not (tmp_path / "receipt.json").exists()


def test_a_refusal_writes_nothing(
    github: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    evidence = Evidence()
    _failed(evidence)
    assert subject.main(_arguments(evidence, tmp_path)) == 2
    assert "scenarios did not pass" in capsys.readouterr().err
    assert not (tmp_path / "receipt.json").exists()


def test_the_promotion_takes_this_receipt_as_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = candidates.Checkout(tmp_path, Authority())
    evidence = Evidence()
    evidence.declaration = checkout.declaration
    evidence.observed = json.loads(
        json.dumps(evidence.observed)
        .replace(cases.SUBJECT["candidate_digest"], "sha256:" + candidates.HEX)
        .replace(cases.SUBJECT["source_revision"], checkout.source)
    )
    evidence.results = [
        result(evidence.declaration, platform) for platform in ("linux/amd64", "linux/arm64")
    ]
    raw = evidence.build()
    # Written into the checkout byte for byte, and quoted by the deployed acceptance.
    checkout.b, encode = json.loads(raw), candidates.encode
    monkeypatch.setattr(candidates, "encode", lambda v: raw if v is checkout.b else encode(v))
    revision = checkout.commit()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_RUN_ID", "78")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    promoted = promotion.promote_runtime_candidate(
        candidate=candidates.HEX,
        approved=encode(cases.approval("environment_review")),
        before=candidates.observation(),
        after=candidates.observation(),
        revision=revision,
        trusted_root=checkout.authority.trusted_root,
        now=candidates.NOW,
    )
    assert parse_promotion(promoted).tested_raw == raw
