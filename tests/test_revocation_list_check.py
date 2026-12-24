"""The check of a revocation list before the host puts it in place, through its command."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from custos.cli import subcommands
from custos.core import runtime_admission
from custos.core.runtime_admission import ENVIRONMENT
from tests.live_admission_fixture import (
    IMAGE,
    REPOSITORY,
    REVISION,
    RUN_REVOCATION,
    Host,
    running_image,
    text,
)
from tests.signed_file_fixture import Authority, workflow_run

ALL = ["candidate_digest", "source_revision", "receipt_b", "receipt_a", "promotion_receipt"]


@pytest.fixture(scope="module")
def authority() -> Authority:
    return Authority()


class Checking(Host):
    """A host with list 10 seen by its runner, and list 11 to be checked."""

    def __init__(self, root: Path, authority: Authority, capsys: Any) -> None:
        super().__init__(root, authority)
        self.capsys = capsys
        self.admit()
        self.publish(11)
        self.options = {
            "--list": self.inputs.revocation_list,
            "--bundle": self.inputs.revocation_bundle,
            "--trusted-root": self.inputs.sigstore_trusted_root,
            "--production-state-root": self.state_root,
            "--image-digest": IMAGE,
            "--promotion-receipt": self.inputs.promotion_receipt,
            "--promotion-bundle": self.inputs.promotion_bundle,
        }

    def argv(self) -> list[str]:
        words = [str(word) for pair in self.options.items() for word in pair]
        return ["revocation-list", "check", *words]

    def check(self) -> tuple[int, dict[str, Any]]:
        self.capsys.readouterr()
        code = subcommands.main(self.argv())
        (line,) = self.capsys.readouterr().out.splitlines()
        return code, json.loads(line)

    def refused(self) -> tuple[int, str, str]:
        code, line = self.check()
        assert line["outcome"] == "unusable"
        return code, line["reason_code"], line["reason_class"]


@pytest.fixture
def host(
    tmp_path: Path, authority: Authority, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> Checking:
    running_image(monkeypatch, tmp_path)
    for name in ENVIRONMENT.values():
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("custos.core.runtime_revocation.REREAD_SECONDS", 0.0)
    return Checking(tmp_path / "host", authority, capsys)


def test_a_newer_list_is_usable_and_nothing_is_written(host: Checking) -> None:
    before = {path: path.read_bytes() for path in host.root.rglob("*") if path.is_file()}
    code, line = host.check()
    checked_at = line.pop("checked_at")
    assert checked_at.endswith("Z")
    assert (code, line) == (
        0,
        {
            "schema_version": 1,
            "check": "revocation_list",
            "outcome": "usable",
            "reason_code": None,
            "reason_class": "none",
            "revocation_sequence": 11,
            "revocation_issued_at": text(host.now),
            "revocation_expires_at": text(host.now + timedelta(hours=72)),
            "highest_seen_sequence": 10,
            "candidate_digest": IMAGE,
            "source_revision": REVISION,
            "checked_against": ALL,
            "promotion_issue": None,
        },
    )
    after = {path: path.read_bytes() for path in host.root.rglob("*") if path.is_file()}
    assert after == before


def test_a_state_root_that_cannot_be_written_is_enough(host: Checking) -> None:
    directories = [host.state_file.parent, host.state_root]
    for directory in directories:
        directory.chmod(0o500)
    try:
        assert host.check()[0] == 0
    finally:
        for directory in directories:
            directory.chmod(0o700)


@pytest.mark.parametrize("kind", ALL)
def test_a_list_that_names_this_image_says_what_it_names(host: Checking, kind: str) -> None:
    host.publish(11, kind)
    code, line = host.check()
    assert (code, line["outcome"], line["reason_code"], line["reason_class"]) == (
        3,
        "revoked",
        f"revoked_{kind}",
        "revoked",
    )


def test_a_revocation_goes_before_the_age_of_the_list(host: Checking) -> None:
    host.publish(11, "candidate_digest", issued=host.now - timedelta(hours=80))
    assert host.check()[1]["reason_code"] == "revoked_candidate_digest"


# What makes a list unusable


@pytest.mark.parametrize(
    "run",
    [
        RUN_REVOCATION | {"runner_environment": "self-hosted"},
        workflow_run(REPOSITORY, "promote-runtime-candidate.yml"),
    ],
    ids=["another kind of machine", "another workflow"],
)
def test_the_signer_and_its_machine_count(host: Checking, run: dict[str, str]) -> None:
    assert run != RUN_REVOCATION
    host.publish(11, run=run)
    assert host.refused() == (4, "revocation_identity_mismatch", "invalid")


def test_a_signature_over_other_bytes_does_not_count(host: Checking) -> None:
    raw = host.inputs.revocation_list.read_bytes()
    host.inputs.revocation_list.write_bytes(raw + b"\n")
    assert host.refused() == (4, "revocation_signature_invalid", "invalid")


def test_a_list_older_than_the_runner_has_seen(host: Checking) -> None:
    host.publish(9)
    assert host.refused() == (4, "revocation_sequence_rollback", "invalid")
    _, line = host.check()
    assert (line["revocation_sequence"], line["highest_seen_sequence"]) == (9, 10)


def test_an_older_list_is_a_rollback_whatever_it_names(host: Checking) -> None:
    host.publish(9, "candidate_digest")
    assert host.refused()[1] == "revocation_sequence_rollback"


def test_the_same_list_again_is_usable(host: Checking) -> None:
    host.publish(10)
    assert host.check()[0] == 0


def test_a_list_that_has_expired(host: Checking) -> None:
    host.publish(11, issued=host.now - timedelta(hours=73))
    assert host.refused() == (4, "revocation_list_expired", "aged")


def test_a_list_from_the_future(host: Checking) -> None:
    host.publish(11, issued=host.now + timedelta(minutes=30))
    assert host.refused()[1] == "timestamp_in_future"


@pytest.mark.parametrize(
    ("option", "code"),
    [
        ("--list", "input_missing_revocation_list"),
        ("--bundle", "input_missing_revocation_bundle"),
        ("--trusted-root", "trusted_root_unreadable"),
        ("--production-state-root", "revocation_state_unreadable"),
    ],
)
def test_a_path_that_leads_nowhere(host: Checking, option: str, code: str) -> None:
    host.options[option] = host.root / "nowhere"
    assert host.refused()[:2] == (4, code)


def test_a_damaged_number_is_not_taken_for_none(host: Checking) -> None:
    host.state_file.write_text("{}")
    assert host.refused()[:2] == (4, "revocation_state_unreadable")


def test_a_runner_that_has_seen_no_list_yet(host: Checking) -> None:
    host.state_file.unlink()
    code, line = host.check()
    assert (code, line["highest_seen_sequence"]) == (0, 0)


def test_an_image_that_does_not_say_what_it_was_built_from(
    host: Checking, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime_admission, "RUNTIME_SOURCE_REVISION_FILE", host.root / "nowhere")
    assert host.refused()[:2] == (4, "running_revision_unavailable")


@pytest.mark.parametrize(
    "broken_part",
    [
        "custos.core.runtime_admission.read_high_water",
        "custos.core.runtime_revocation.read_revocation_list",
    ],
)
def test_an_unexpected_error_is_an_answer(
    host: Checking, monkeypatch: pytest.MonkeyPatch, broken_part: str
) -> None:
    def broken(*_: Any) -> None:
        raise RuntimeError("nobody expected this")

    monkeypatch.setattr(broken_part, broken)
    assert host.refused() == (4, "admission_internal_error", "invalid")


# The image and its receipts


@pytest.mark.parametrize(
    ("digest", "code"),
    [(None, "input_missing_image_digest"), ("sha256:short", "image_digest_malformed")],
)
def test_the_image_has_to_be_named(host: Checking, digest: str | None, code: str) -> None:
    del host.options["--image-digest"]
    if digest:
        host.options["--image-digest"] = digest
    assert host.refused()[:2] == (4, code)


def test_without_the_promotion_only_the_image_is_compared(host: Checking) -> None:
    del host.options["--promotion-receipt"], host.options["--promotion-bundle"]
    host.publish(11, "receipt_a")
    code, line = host.check()
    assert (code, line["checked_against"], line["promotion_issue"]) == (0, ALL[:2], None)
    host.publish(11, "source_revision")
    assert host.check()[0] == 3


@pytest.mark.parametrize("option", ["--promotion-receipt", "--promotion-bundle"])
def test_a_list_is_judged_although_the_receipts_are_not_readable(
    host: Checking, option: str
) -> None:
    """The host goes on replacing the list, and is told that the receipts are at fault."""
    name = "input_missing_" + option.removeprefix("--").replace("-", "_")
    host.options[option] = host.root / "nowhere"
    code, line = host.check()
    assert (code, line["checked_against"], line["promotion_issue"]) == (0, ALL[:2], name)
    del host.options[option]
    assert host.check()[1]["promotion_issue"] == name
    host.publish(11, "candidate_digest")
    assert host.check()[0] == 3


def test_a_promotion_of_another_image_is_said(host: Checking) -> None:
    host.options["--image-digest"] = "sha256:" + "9" * 64
    code, line = host.check()
    assert (code, line["promotion_issue"]) == (0, "candidate_binding_mismatch")


def test_a_fault_in_the_receipts_is_not_one_of_the_list(
    host: Checking, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: Any) -> None:
        raise RuntimeError("nobody expected this")

    monkeypatch.setattr(runtime_admission, "_promotion", broken)
    code, line = host.check()
    assert (code, line["promotion_issue"]) == (0, "admission_internal_error")


def test_what_the_container_was_given_is_the_default(
    host: Checking, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in host.environment().items():
        monkeypatch.setenv(name, value)
    for option in (
        "--trusted-root",
        "--image-digest",
        "--promotion-receipt",
        "--promotion-bundle",
    ):
        del host.options[option]
    code, line = host.check()
    assert (code, line["candidate_digest"], line["checked_against"]) == (0, IMAGE, ALL)


def test_the_mounted_list_is_never_checked_by_default(
    host: Checking, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    for name, value in host.environment().items():
        monkeypatch.setenv(name, value)
    del host.options["--list"]
    with pytest.raises(SystemExit) as stopped:
        host.check()
    assert stopped.value.code == 2


def test_the_log_does_not_mix_with_the_answer(host: Checking) -> None:
    """In a process of its own, as the host calls it, and with something to log."""
    program = (
        "import sys; from custos.core import runtime_admission; "
        "runtime_admission._image_digest = None; "
        "from custos.cli.subcommands import main; sys.exit(main(sys.argv[1:]))"
    )
    finished = subprocess.run(
        [sys.executable, "-c", program, *host.argv()], capture_output=True, text=True, timeout=60
    )
    (line,) = finished.stdout.splitlines()
    assert (finished.returncode, json.loads(line)["reason_code"]) == (4, "admission_internal_error")
    assert "revocation_list_check_failed" in finished.stderr
