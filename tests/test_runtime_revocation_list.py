"""The revocation list: what it is written from, who may sign it, how it is published."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from custos.contracts.runtime_admission_inputs import (
    PRIORITY,
    InputError,
    parse_document,
    parse_revocation_list,
    revocation_schema,
)
from custos.core.signed_admission import REVOCATION_IDENTITY
from scripts import runtime_revocation_list as subject
from scripts.runtime_acceptance_approval import ApprovalRefused
from scripts.runtime_revocation_list import (
    CURRENT,
    ENTRIES,
    ENTRIES_SCHEMA,
    REPOSITORY,
    RevocationRefused,
    check_list,
    publish,
    write_list,
)
from scripts.toolkit_rc_oci import OciRegistryClient, OciRegistryError, sha256_digest
from tests.runtime_candidate_fixture import encode, git
from tests.signed_file_fixture import Authority, workflow_run
from tests.test_toolkit_rc_oci_distribution import RegistryState, _registry
from tests.workflow_shape import ROOT

NOW = datetime(2026, 12, 24, 3, 17, 5, 999, tzinfo=UTC)
ENTRY = {"kind": "candidate_digest", "value": "sha256:" + "a" * 64}
WORKFLOW = "revoke-runtime-admission.yml"


@pytest.fixture(scope="module")
def authority() -> Authority:
    return Authority()


class Main:
    """A checkout of main as the workflow sees it, with one commit of the entries."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir()
        git(root, "init", "-q", "-b", "main")
        self.entries([])
        self.head = self.land("first")
        self.asked: list[str] = []
        self.commit: dict[str, Any] = {
            "author": {"login": "octocat"},
            "committer": {"login": "web-flow"},
        }

    def entries(self, entries: list[Any], **other: Any) -> None:
        path = self.root / ENTRIES
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(encode({"schema_version": 1, "entries": entries, **other}))

    def land(self, message: str) -> str:
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", message)
        git(self.root, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.head = git(self.root, "rev-parse", "HEAD")
        return self.head

    def fetch(self, path: str) -> Any:
        self.asked.append(path)
        return self.commit

    def write(self, **changes: str) -> dict[str, Any]:
        environment = {
            "GITHUB_RUN_NUMBER": "7",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_SHA": self.head,
            "GITHUB_TRIGGERING_ACTOR": "operator",
            **changes,
        }
        return json.loads(write_list(environment=environment, now=NOW, fetch=self.fetch))


@pytest.fixture
def main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Main:
    checkout = Main(tmp_path / "checkout")
    monkeypatch.chdir(checkout.root)
    return checkout


def list_of(sequence: int, *, entries: list[Any] | None = None, **changes: Any) -> bytes:
    issued = datetime.now(UTC).replace(microsecond=0)
    value = {
        "schema_version": 1,
        "entries_commit": "4" * 40,
        "entries_author": "octocat",
        "triggering_actor": "operator",
        "sequence": sequence,
        "issued_at": issued.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expires_at": (issued + timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "entries": entries or [],
        **changes,
    }
    return encode(value)


# The committed file


def test_the_committed_entries_are_valid_and_revoke_nothing_yet() -> None:
    value = parse_document((ROOT / ENTRIES).read_bytes(), ENTRIES_SCHEMA)
    assert value == {"schema_version": 1, "entries": []}


def test_the_guide_names_every_kind_and_the_exact_signer() -> None:
    guide = (ROOT / "docs/authority/runtime-revocation-list.md").read_text()
    assert all(f"| `{kind}` |" in guide for kind in PRIORITY)
    assert REVOCATION_IDENTITY in guide
    assert f"{subject.REGISTRY}/{REPOSITORY}" in guide
    assert revocation_schema()["x-contract-id"] in guide
    assert subject.LIST_NAME in guide
    assert subject.BUNDLE_NAME in guide


# Writing


def test_a_list_holds_the_entries_of_main_and_who_changed_them(main: Main) -> None:
    main.entries([ENTRY])
    changed = main.land("revoke one image")
    (main.root / "other").write_text("later")
    main.land("something else")
    assert main.write() == {
        "schema_version": 1,
        "entries_commit": changed,
        "entries_author": "octocat",
        "triggering_actor": "operator",
        "sequence": 7,
        "issued_at": "2026-12-24T03:17:05Z",
        "expires_at": "2026-12-27T03:17:05Z",
        "entries": [ENTRY],
    }
    assert main.asked == [f"commits/{changed}"]


def test_a_merge_counts_as_the_change_and_not_the_commit_inside_it(main: Main) -> None:
    git(main.root, "checkout", "-qb", "change")
    main.entries([ENTRY])
    git(main.root, "commit", "-qam", "inside the pull request")
    inside = git(main.root, "rev-parse", "HEAD")
    git(main.root, "checkout", "-q", "main")
    git(main.root, "merge", "-q", "--no-ff", "-m", "merge", "change")
    git(main.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    main.head = git(main.root, "rev-parse", "HEAD")
    assert main.write()["entries_commit"] == main.head != inside


@pytest.mark.parametrize(
    ("commit", "expected"),
    [
        ({"author": None, "committer": {"login": "merger"}}, "merger"),
        ({"author": {"login": ""}, "committer": {"login": "merger"}}, "merger"),
        ({"author": None, "committer": None}, None),
        ({}, None),
    ],
)
def test_the_author_is_a_github_account_or_the_list_is_refused(
    main: Main, commit: dict[str, Any], expected: str | None
) -> None:
    main.commit = commit
    if expected:
        assert main.write()["entries_author"] == expected
    else:
        with pytest.raises(RevocationRefused, match="entries_author_unknown"):
            main.write()


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"GITHUB_RUN_ATTEMPT": "2"}, "run_repeated"),
        ({"GITHUB_RUN_NUMBER": "0"}, "run_number_unknown"),
        ({"GITHUB_RUN_NUMBER": "7\n"}, "run_number_unknown"),
        ({"GITHUB_RUN_NUMBER": ""}, "run_number_unknown"),
        ({"GITHUB_SHA": "5" * 40}, "workflow_revision_mismatch"),
    ],
)
def test_a_run_that_cannot_give_a_fresh_number_is_refused(
    main: Main, changes: dict[str, str], code: str
) -> None:
    with pytest.raises(RevocationRefused) as refused:
        main.write(**changes)
    assert refused.value.code == code


def test_entries_that_main_no_longer_holds_are_not_signed(main: Main) -> None:
    old = main.head
    main.entries([ENTRY])
    main.land("revoke one image")
    git(main.root, "checkout", "-q", old)
    main.head = old
    with pytest.raises(RevocationRefused, match="entries_changed_on_main"):
        main.write()


def test_entries_changed_after_the_checkout_are_not_signed(main: Main) -> None:
    main.entries([ENTRY])
    with pytest.raises(RevocationRefused, match="entries_changed_on_main"):
        main.write()


def test_a_shallow_checkout_is_refused(main: Main, tmp_path: Path, monkeypatch: Any) -> None:
    copy = tmp_path / "shallow"
    git(main.root, "clone", "-q", "--depth", "1", main.root.as_uri(), str(copy))
    monkeypatch.chdir(copy)
    with pytest.raises(ApprovalRefused, match="shallow"):
        main.write()


@pytest.mark.parametrize(
    "entries",
    [
        [{"kind": "candidate_digest", "value": "a" * 64}],
        [{"kind": "everything", "value": "a" * 64}],
        [{"kind": "receipt_a"}],
        [{**ENTRY, "reason": "why"}],
        [ENTRY, ENTRY],
        ["a" * 64],
    ],
)
def test_malformed_entries_are_never_signed(main: Main, entries: list[Any]) -> None:
    main.entries(entries)
    main.land("bad")
    with pytest.raises(InputError):
        main.write()


def test_a_list_that_a_reader_would_refuse_is_never_signed(main: Main) -> None:
    with pytest.raises(InputError):
        main.write(GITHUB_TRIGGERING_ACTOR="not an account")
    main.commit = {"author": {"login": "not/an/account"}}
    with pytest.raises(InputError):
        main.write()


def test_unknown_fields_next_to_the_entries_are_refused(main: Main) -> None:
    main.entries([], sequence=9)
    main.land("bad")
    with pytest.raises(InputError):
        main.write()


# Checking


def test_a_list_signed_by_the_workflow_is_accepted(authority: Authority) -> None:
    raw = list_of(7, entries=[ENTRY])
    for trigger in ("workflow_dispatch", "schedule"):
        run = workflow_run(subject.CUSTOS, WORKFLOW, trigger=trigger)
        parsed = check_list(raw, authority.sign(raw, run), authority.trusted_root, authority.now)
        assert parsed.sequence == 7
        assert parsed.entries == {("candidate_digest", ENTRY["value"])}


@pytest.mark.parametrize(
    "run",
    [
        workflow_run(subject.CUSTOS, WORKFLOW, trigger="push"),
        workflow_run(subject.CUSTOS, WORKFLOW, trigger="pull_request"),
        workflow_run(subject.CUSTOS, WORKFLOW, runner_environment="self-hosted"),
        workflow_run(subject.CUSTOS, WORKFLOW, source_ref="refs/heads/other"),
        workflow_run(subject.CUSTOS, WORKFLOW)
        | {"repository": "https://github.com/example/custos"},
        workflow_run(subject.CUSTOS, WORKFLOW, issuer="https://issuer.example"),
        workflow_run(subject.CUSTOS, "promote-runtime-candidate.yml"),
        workflow_run(subject.CUSTOS, "accept-runtime-candidate.yml"),
        workflow_run("example/custos", WORKFLOW),
        workflow_run(
            subject.CUSTOS,
            WORKFLOW,
            identity=REVOCATION_IDENTITY.replace("refs/heads/main", "refs/heads/other"),
        ),
    ],
    ids=lambda run: "|".join(run.values())[-60:],
)
def test_nobody_else_may_sign_a_list(authority: Authority, run: dict[str, str]) -> None:
    raw = list_of(7)
    with pytest.raises(RevocationRefused, match="revocation_identity_mismatch|signature_invalid"):
        check_list(raw, authority.sign(raw, run), authority.trusted_root, authority.now)


def test_a_bundle_over_other_bytes_is_refused(authority: Authority) -> None:
    run = workflow_run(subject.CUSTOS, WORKFLOW)
    bundle = authority.sign(list_of(7), run)
    with pytest.raises(RevocationRefused, match="revocation_signature_invalid"):
        check_list(list_of(8), bundle, authority.trusted_root, authority.now)


@pytest.mark.parametrize(
    ("hours", "code"), [(73, "revocation_list_expired"), (-1, "timestamp_in_future")]
)
def test_a_list_outside_its_time_is_refused(authority: Authority, hours: int, code: str) -> None:
    raw = list_of(7)
    bundle = authority.sign(raw, workflow_run(subject.CUSTOS, WORKFLOW))
    at = authority.now + timedelta(hours=hours)
    with pytest.raises(RevocationRefused, match=code):
        check_list(raw, bundle, authority.trusted_root, at)


def test_a_signed_list_of_another_shape_is_refused(authority: Authority) -> None:
    raw = list_of(7, note="extra")
    bundle = authority.sign(raw, workflow_run(subject.CUSTOS, WORKFLOW))
    with pytest.raises(InputError):
        check_list(raw, bundle, authority.trusted_root, authority.now)


# Publishing


def client_of(registry: str) -> OciRegistryClient:
    # The fake registry answers uploads under one fixed repository path.
    return OciRegistryClient(registry, "custos/toolkit", username="publisher", token="token")


def test_both_files_become_one_artifact_with_two_tags() -> None:
    raw = list_of(7)
    with _registry(RegistryState(require_bearer=True)) as (registry, state):
        digest = publish(client_of(registry), raw, b"bundle", 7)
    assert state.manifests["sequence-7"] == state.manifests[CURRENT] == state.manifests[digest]
    manifest = json.loads(state.manifests[digest][1])
    assert manifest["artifactType"] == subject.ARTIFACT_TYPE
    names = "org.opencontainers.image.title"
    found = {row["annotations"][names]: state.blobs[row["digest"]] for row in manifest["layers"]}
    assert found == {
        "runtime-revocations.json": raw,
        "runtime-revocations.sigstore.json": b"bundle",
    }
    assert state.blobs[manifest["config"]["digest"]] == b"{}"
    assert manifest["annotations"]["org.opencontainers.image.source"] == (
        "https://github.com/the-alephain-guild/custos"
    )


def test_the_moving_tag_only_goes_forward() -> None:
    with _registry() as (registry, state):
        client = client_of(registry)
        publish(client, list_of(7), b"seven", 7)
        newest = publish(client, list_of(9), b"nine", 9)
        for sequence in (9, 8, 1):
            with pytest.raises(RevocationRefused, match="sequence_already_published"):
                publish(client, list_of(sequence), b"late", sequence)
        assert state.manifests[CURRENT][0] == newest
        assert "sequence-8" not in state.manifests


def test_a_numbered_tag_is_written_once_even_without_the_moving_tag() -> None:
    with _registry() as (registry, state):
        client = client_of(registry)
        first = publish(client, list_of(7), b"seven", 7)
        del state.manifests[CURRENT]
        with pytest.raises(RevocationRefused, match="sequence_already_published"):
            publish(client, list_of(7, entries=[ENTRY]), b"other", 7)
        assert state.manifests["sequence-7"][0] == first


def test_an_unreadable_published_list_stops_the_run() -> None:
    with _registry() as (registry, state):
        content = b'{"layers":[]}'
        state.manifests[CURRENT] = (sha256_digest(content), content)
        with pytest.raises(RevocationRefused, match="published_list_unreadable"):
            publish(client_of(registry), list_of(7), b"seven", 7)
        assert "sequence-7" not in state.manifests


def test_a_registry_that_fails_is_not_a_success() -> None:
    with _registry() as (registry, state):
        state.next_manifest_status = 500
        with pytest.raises(OciRegistryError):
            publish(client_of(registry), list_of(7), b"seven", 7)
        assert CURRENT not in state.manifests


# The command


def test_the_command_writes_one_new_file(
    main: Main, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, value in {
        "GITHUB_RUN_NUMBER": "7",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_SHA": main.head,
        "GITHUB_TRIGGERING_ACTOR": "operator",
        "GITHUB_TOKEN": "secret-token",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(subject, "github", lambda token: main.fetch)
    output = main.root.parent / "list.json"
    assert subject.main(["write", "--output", str(output)]) == 0
    assert parse_revocation_list(output.read_bytes()).sequence == 7
    before = output.read_bytes()
    assert subject.main(["write", "--output", str(output)]) == 2
    assert output.read_bytes() == before
    monkeypatch.delenv("GITHUB_RUN_ATTEMPT")
    assert subject.main(["write", "--output", str(output) + ".2"]) == 2
    printed = capsys.readouterr()
    assert "secret-token" not in printed.out + printed.err


def test_the_command_publishes_nothing_that_it_has_not_checked(
    authority: Authority, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = list_of(7)
    files = tmp_path / "list.json", tmp_path / "bundle.json"
    arguments = ["publish", "--list", str(files[0]), "--bundle", str(files[1])]
    published: list[int] = []
    monkeypatch.setenv("GITHUB_ACTOR", "operator")
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    monkeypatch.setattr(subject, "production_trusted_root", lambda: authority.trusted_root)
    monkeypatch.setattr(
        subject,
        "publish",
        lambda client, raw, bundle, sequence: published.append(sequence) or "sha256:" + "0" * 64,
    )
    files[0].write_bytes(raw)
    files[1].write_bytes(authority.sign(raw, workflow_run(subject.CUSTOS, WORKFLOW)))
    assert subject.main(["check", *arguments[1:]]) == 0
    assert published == []
    assert subject.main(arguments) == 0
    assert published == [7]
    other = workflow_run(subject.CUSTOS, "accept-runtime-candidate.yml")
    files[1].write_bytes(authority.sign(raw, other))
    assert subject.main(arguments) == 2
    assert published == [7]
