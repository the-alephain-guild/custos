"""``arx-runner restart check``: one line and an exit code, from what a start would decide."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from custos.cli.subcommands import main
from custos.core import runtime_admission
from tests.test_runtime_admission import Host, authority, capability, host  # noqa: F401 - fixtures


@pytest.fixture
def ask(host: Host, capability: Path, monkeypatch, capsys) -> Any:  # noqa: F811
    for name, variable in runtime_admission.ENVIRONMENT.items():
        monkeypatch.setenv(variable, str(getattr(host.inputs, name)))
    now = [host.now]
    preflight = runtime_admission.preflight

    def at_the_hosts_time(*inputs: Any, now: Any) -> Any:
        assert now.tzinfo is not None
        return preflight(*inputs, now=clock[0], pause=lambda _seconds: None)

    clock = now
    monkeypatch.setattr("custos.cli.subcommands.restart.preflight", at_the_hosts_time)

    def run(*options: str, later: timedelta = timedelta()) -> tuple[int, dict[str, Any]]:
        clock[0] = host.now + later
        capsys.readouterr()
        state_root = ["--production-state-root", str(host.state_root)]
        status = main(["restart", "check", *state_root, *options])
        line, rest = capsys.readouterr().out.split("\n", 1)
        assert rest == ""
        return status, json.loads(line)

    (host.state_root).mkdir(parents=True, exist_ok=True)
    return lambda *options, **when: run("--runner-capability", str(capability), *options, **when)


def test_what_a_start_would_admit_is_usable(ask: Any, host: Host) -> None:  # noqa: F811
    status, report = ask()
    assert status == 0
    assert (report["schema_version"], report["check"]) == (1, "restart")
    assert (report["outcome"], report["reason_code"], report["reason_class"]) == (
        "usable",
        None,
        "none",
    )
    assert report["candidate_digest"] == host.inputs.image_digest
    assert report["revocation_sequence"] == 10
    assert not host.state_file.exists(), "asking accepts nothing"


def test_a_list_that_names_this_image_calls_a_person(ask: Any, host: Host) -> None:  # noqa: F811
    host.publish(11, "candidate_digest")
    status, report = ask()
    assert (status, report["outcome"]) == (3, "revoked")
    assert report["reason_code"] == "revoked_candidate_digest"


def test_what_runs_out_within_a_day_is_not_usable(ask: Any) -> None:
    status, report = ask(later=timedelta(hours=48))
    assert (status, report["outcome"]) == (4, "unusable")
    assert report["reason_code"] == "revocation_list_expiring"


def test_an_option_goes_before_the_environment(ask: Any, tmp_path: Path) -> None:
    status, report = ask("--runtime-revocation-list", str(tmp_path / "none"))
    assert (status, report["reason_code"]) == (4, "input_missing_revocation_list")


def test_outside_the_container_nothing_is_usable(ask: Any, monkeypatch) -> None:
    for variable in runtime_admission.ENVIRONMENT.values():
        monkeypatch.delenv(variable)
    status, report = ask()
    assert (status, report["reason_code"]) == (4, "inputs_absent")
