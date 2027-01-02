"""Who approved a protected run, under the approval policy that main holds at that time."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from custos.contracts.runtime_admission_inputs import InputError
from custos.contracts.runtime_candidate_receipts import PROMOTION, SELF
from custos.contracts.runtime_candidate_receipts import approval as approval_schema
from scripts import runtime_acceptance_approval as approvals
from scripts.runtime_acceptance_approval import ApprovalRefused
from tests.runtime_candidate_fixture import encode, git

ROOT = Path(__file__).resolve().parents[1]
DECLARATION = Path("docs/authority/runtime-acceptance/candidates/example.json")
DAY = "2026-10-0{}T00:00:00Z".format
NOW = datetime(2026, 10, 9, tzinfo=UTC)


def version(mode: str, hours: int = 24, at: str = DAY(1)) -> dict[str, Any]:
    return {"approval_mode": mode, "cooling_period_hours": hours, "effective_at": at}


@pytest.fixture
def main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Commit a policy with these versions to main on that day of October 2026."""
    git(tmp_path, "init", "-q", "-b", "main")
    monkeypatch.chdir(tmp_path)

    def commit(day: int, *versions: dict[str, Any], raw: bytes | None = None) -> None:
        path = tmp_path / approvals.POLICY
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw or encode({"schema_version": 1, "versions": list(versions)}))
        git(tmp_path, "add", ".")
        git(tmp_path, "commit", "-qm", "policy", at=DAY(day))

    return commit


def mode(now: datetime = NOW) -> str:
    return approvals.policy_in_force(now)[0]


def test_the_policy_of_this_repository_reads() -> None:
    raw = (ROOT / approvals.POLICY).read_bytes()
    value = approvals.parse_document(raw, approvals.POLICY_SCHEMA)
    assert [row["approval_mode"] for row in value["versions"]] == ["self"]


def test_the_digest_is_of_the_exact_file(main, tmp_path: Path) -> None:
    main(1, version("self"))
    raw = (tmp_path / approvals.POLICY).read_bytes()
    assert approvals.policy_in_force(NOW) == ("self", hashlib.sha256(raw).hexdigest())


def test_a_stricter_version_counts_at_once(main) -> None:
    main(1, version("self"))
    main(5, version("self"), version("separate", at=DAY(9)))
    assert mode(datetime(2026, 10, 5, tzinfo=UTC)) == "separate"
    assert mode(datetime(2026, 10, 4, 23, 59, 59, tzinfo=UTC)) == "self"


@pytest.mark.parametrize(
    "at,allowed", [(DAY(6), True), ("2026-10-05T23:59:59Z", False), (DAY(1), False)]
)
def test_a_looser_version_waits_for_the_cooling_period(main, at: str, allowed: bool) -> None:
    main(1, version("separate"))
    main(5, version("separate"), version("self", at=at))
    if not allowed:
        # Not even the version before it is used: the file as a whole is wrong.
        with pytest.raises(ApprovalRefused, match="cooling"):
            mode()
        return
    assert mode(datetime(2026, 10, 5, 23, 59, 59, tzinfo=UTC)) == "separate"
    assert mode(datetime(2026, 10, 6, tzinfo=UTC)) == "self"


def test_a_shorter_cooling_period_is_looser_too(main) -> None:
    main(1, version("separate", 48))
    main(5, version("separate", 48), version("separate", 0, at=DAY(6)))
    with pytest.raises(ApprovalRefused, match="cooling"):
        mode()


def test_a_pending_looser_version_is_not_a_step_to_skip_the_wait(main) -> None:
    main(1, version("separate"))
    first = [version("separate"), version("self", at=DAY(6))]
    main(5, *first)
    main(5, *first, version("self", at=DAY(5)))
    with pytest.raises(ApprovalRefused, match="cooling"):
        mode()


def test_a_pending_looser_version_can_be_withdrawn(main) -> None:
    main(1, version("separate"))
    first = [version("separate"), version("self", at=DAY(6))]
    main(5, *first)
    main(5, *first, version("separate"))
    assert mode() == "separate"


def test_a_version_is_never_changed_or_removed(main) -> None:
    main(1, version("separate"))
    main(2, version("separate"), version("separate", 48))
    main(3, version("self"), version("separate", 48))
    with pytest.raises(ApprovalRefused, match="only grow"):
        mode()


def test_a_version_is_never_dropped(main) -> None:
    main(1, version("self"), version("separate"))
    main(2, version("self"))
    with pytest.raises(ApprovalRefused, match="only grow"):
        mode()


def test_an_earlier_commit_time_does_not_shorten_the_wait(main, tmp_path: Path) -> None:
    """A commit that claims to be older than what main already held arrives after it."""
    main(1, version("separate"))
    git(tmp_path, "commit", "-q", "--allow-empty", "-m", "later work", at=DAY(7))
    main(3, version("separate"), version("self", at=DAY(4)))
    with pytest.raises(ApprovalRefused, match="cooling"):
        mode()


def test_a_pull_request_counts_from_its_merge(main, tmp_path: Path) -> None:
    main(1, version("separate"))
    git(tmp_path, "checkout", "-qb", "change")
    main(2, version("separate"), version("self", at=DAY(3)))
    git(tmp_path, "checkout", "-q", "main")
    git(tmp_path, "merge", "-q", "--no-ff", "-m", "merge", "change", at=DAY(5))
    with pytest.raises(ApprovalRefused, match="cooling"):
        mode()


def test_the_checkout_holds_what_main_holds(main, tmp_path: Path) -> None:
    with pytest.raises(ApprovalRefused):
        mode()
    main(1, version("separate"))
    (tmp_path / approvals.POLICY).write_bytes(
        encode({"schema_version": 1, "versions": [version("self")]})
    )
    with pytest.raises(ApprovalRefused, match="differs"):
        mode()


def test_a_shallow_checkout_is_refused(main, tmp_path: Path, monkeypatch) -> None:
    main(1, version("self"))
    main(2, version("self"), version("separate"))
    git(tmp_path, "clone", "-q", "--depth=1", f"file://{tmp_path}", "shallow")
    monkeypatch.chdir(tmp_path / "shallow")
    with pytest.raises(ApprovalRefused, match="shallow"):
        mode()


@pytest.mark.parametrize(
    "change",
    [
        {"approval_mode": "none"},
        {"cooling_period_hours": -1},
        {"cooling_period_hours": True},
        {"effective_at": "2026-10-01"},
        {"note": "x"},
    ],
)
def test_a_policy_of_another_shape_is_refused(main, change) -> None:
    main(1, {**version("self"), **change})
    with pytest.raises(InputError):
        mode()


# The run.


def review(login: str, *environments: str, state: str = "approved") -> dict[str, Any]:
    names = environments or (PROMOTION.environment,)
    return {
        "state": state,
        "comment": "read both receipts",
        "user": {"login": login},
        "environments": [{"name": name, "created_at": DAY(1)} for name in names],
    }


def setting(*logins: str, prevent: bool = True) -> dict[str, Any]:
    reviewers = [{"type": "User", "reviewer": {"login": login}} for login in logins]
    return {
        "protection_rules": [
            {"type": "branch_policy"},
            {
                "type": "required_reviewers",
                "prevent_self_review": prevent,
                "reviewers": reviewers,
            },
        ]
    }


def record(reviews, *, environment=PROMOTION.environment, setting=None, pulls=None, **named):
    def fetch(path: str) -> Any:
        if path == "actions/runs/7/approvals":
            return reviews
        if path == f"environments/{environment}":
            return setting
        assert path.startswith("commits/") and path.endswith("/pulls"), path
        return pulls

    arguments = {
        "environment": environment,
        "declaration": DECLARATION,
        "run_id": "7",
        "triggering_actor": "operator",
        "actor": "operator",
        "now": NOW,
        "fetch": fetch,
    }
    return approvals.record(**{**arguments, **named})


@pytest.mark.parametrize("role", [PROMOTION, SELF])
def test_the_only_account_may_approve_itself_and_the_record_says_so(main, role) -> None:
    main(1, version("self"))
    value = record([review("operator", role.environment)], environment=role.environment)
    Draft202012Validator(approval_schema(role)).validate(value)
    assert (value["mode"], value["approvers"], value["same_person"]) == ("self", ["operator"], True)
    assert value["approved_at"] == "2026-10-09T00:00:00Z"


def test_another_approver_is_recorded_as_another(main) -> None:
    main(1, version("self"))
    value = record([review("reviewer"), review("reviewer")])
    assert (value["approvers"], value["same_person"]) == (["reviewer"], False)


@pytest.mark.parametrize(
    "reviews",
    [
        [],
        [review("operator", state="rejected")],
        [review("operator", SELF.environment)],
    ],
)
def test_without_an_approval_of_this_environment_nothing_is_written(main, reviews) -> None:
    main(1, version("self"))
    with pytest.raises(ApprovalRefused, match="nobody approved"):
        record(reviews)


@pytest.mark.parametrize(
    "reviews", [None, {}, {"message": "Not Found"}, [{}], [{**review("a"), "user": None}], ["x"]]
)
def test_an_unknown_answer_is_refused(main, reviews) -> None:
    main(1, version("self"))
    with pytest.raises(ApprovalRefused):
        record(reviews)


@pytest.fixture
def separate(main, tmp_path: Path) -> dict[str, Any]:
    (tmp_path / DECLARATION).parent.mkdir(parents=True)
    (tmp_path / DECLARATION).write_text("{}")
    main(1, version("separate"))
    return {
        "setting": setting("operator", "reviewer"),
        "pulls": [{"user": {"login": "author"}}],
    }


def test_two_people_are_enough(separate) -> None:
    value = record([review("reviewer")], **separate)
    Draft202012Validator(approval_schema(PROMOTION)).validate(value)
    assert (value["mode"], value["same_person"]) == ("separate", False)


@pytest.mark.parametrize(
    "reviews,named",
    [
        ([review("operator")], {}),
        ([review("Operator")], {}),
        ([review("reviewer"), review("operator")], {}),
        ([review("starter")], {"actor": "starter"}),
        ([review("starter")], {"actor": "Starter"}),
        ([review("author")], {}),
    ],
)
def test_the_approver_had_no_other_part_in_the_run(separate, reviews, named) -> None:
    with pytest.raises(ApprovalRefused, match="started this run or proposed"):
        record(reviews, **separate, **named)


@pytest.mark.parametrize(
    "change",
    [
        {"setting": setting("operator", "reviewer", prevent=False)},
        {"setting": setting("operator")},
        {"setting": setting("reviewer", "reviewer")},
        {"setting": {"protection_rules": []}},
        {"setting": {}},
        {"pulls": []},
    ],
)
def test_the_settings_have_to_ask_for_two_people(separate, change) -> None:
    with pytest.raises(ApprovalRefused):
        record([review("reviewer")], **{**separate, **change})


def test_a_declaration_that_is_not_on_main_is_refused(separate) -> None:
    with pytest.raises(ApprovalRefused, match="without a pull request"):
        record([review("reviewer")], **separate, declaration=Path("docs/other.json"))


def test_a_looser_mode_is_not_used_before_it_starts(main) -> None:
    main(1, version("separate"))
    main(8, version("separate"), version("self", at="2026-10-09T00:00:01Z"))
    own = [review("operator")]
    allowed = {"setting": setting("operator", "reviewer"), "pulls": [{"user": {"login": "a"}}]}
    (Path.cwd() / DECLARATION).parent.mkdir(parents=True)
    (Path.cwd() / DECLARATION).write_text("{}")
    git(Path.cwd(), "add", ".")
    git(Path.cwd(), "commit", "-qm", "declaration", at=DAY(8))
    with pytest.raises(ApprovalRefused, match="started this run"):
        record(own, **allowed)
    assert record(own, now=NOW + timedelta(seconds=1))["mode"] == "self"


@pytest.mark.parametrize("named", [{"environment": "production"}, {"run_id": "7/../8"}])
def test_only_the_two_environments_and_a_run_number(main, named) -> None:
    main(1, version("self"))
    with pytest.raises(ApprovalRefused, match="unknown environment or run"):
        record([review("operator")], **named)


def test_the_command_writes_only_a_good_answer(main, monkeypatch, tmp_path: Path, capsys) -> None:
    main(1, version("self"))
    output = tmp_path / "approval.json"
    for name, value in {
        "GITHUB_RUN_ID": "7",
        "GITHUB_TRIGGERING_ACTOR": "operator",
        "GITHUB_ACTOR": "operator",
        "GITHUB_TOKEN": "secret-token",
    }.items():
        monkeypatch.setenv(name, value)
    answers: list[Any] = []
    monkeypatch.setattr(approvals, "github", lambda token: lambda path: answers)
    command = ["--environment", PROMOTION.environment, "--declaration", str(DECLARATION)]
    command += ["--output", str(output)]
    assert approvals.main(command) == 2
    assert not output.exists()
    answers.append(review("operator"))
    assert approvals.main(command) == 0
    assert json.loads(output.read_bytes())["approvers"] == ["operator"]
    assert approvals.main(command) == 2
    assert "secret-token" not in "".join(capsys.readouterr())
    monkeypatch.delenv("GITHUB_TRIGGERING_ACTOR")
    assert approvals.main(command) == 2
