"""What ``arx-runner start`` reads, decides and says about live before anything else."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from custos.cli.subcommands import main
from custos.cli.subcommands import start as start_command
from custos.core.runtime_admission import ENVIRONMENT, LINE_PREFIX, AdmissionInputs
from custos.core.signed_admission import unique_members
from tests.live_admission_fixture import Host, running_image
from tests.signed_file_fixture import Authority
from tests.test_cli_start import _seed_runner_toml

OPTIONS = {
    "promotion_receipt": "--runtime-promotion-receipt",
    "promotion_bundle": "--runtime-promotion-bundle",
    "sigstore_trusted_root": "--runtime-sigstore-trusted-root",
    "image_digest": "--runtime-image-digest",
    "source_revision": "--runtime-source-revision",
}
KEYS = {
    "stage",
    "outcome",
    "reason_code",
    "reason_class",
    "promotion_receipt_sha256",
    "candidate_digest",
    "source_revision",
    "expires_at",
    "revocation_expires_at",
    "revocation_sequence",
    "checked_at",
}


@pytest.fixture(scope="module")
def authority() -> Authority:
    return Authority()


@pytest.fixture
def host(tmp_path: Path, authority: Authority, monkeypatch: pytest.MonkeyPatch) -> Host:
    running_image(monkeypatch, tmp_path)
    made = Host(tmp_path / "host", authority)
    made.state_root.chmod(0o700)
    _seed_runner_toml(made.state_root / "runner.toml")
    return made


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> list[Any]:
    """In order: what reached standard error before each read, and the daemon that started."""
    order: list[Any] = []
    read = start_command.RunnerToml.read

    def runner_toml(path: Path) -> Any:
        order.append(("runner.toml", capsys.readouterr().err))
        return read(path)

    class Credential:
        def assert_binding(self, _metadata: object) -> None:
            return None

    def vault(_self: object) -> Credential:
        order.append(("vault", capsys.readouterr().err))
        return Credential()

    async def daemon(args: Any) -> int:
        order.append(("daemon", args))
        return 0

    monkeypatch.setattr(start_command.RunnerToml, "read", staticmethod(runner_toml))
    monkeypatch.setattr(start_command.MachineCredentialVault, "load", vault)
    monkeypatch.setattr("custos.cli._daemon.run_daemon", daemon)
    return order


def set_environment(monkeypatch: pytest.MonkeyPatch, host: Host) -> None:
    for name, value in host.environment().items():
        monkeypatch.setenv(name, value)


def start(host: Host, *arguments: str, modes: tuple[str, ...] = ("sandbox", "live")) -> int:
    selected = [part for mode in modes for part in ("--enabled-mode", mode)]
    root = ["--production-state-root", str(host.state_root)]
    return main(["start", *root, *selected, *arguments])


def the_line(text: str) -> dict[str, Any]:
    (line,) = [row for row in text.splitlines() if row.startswith("custos-runtime-admission")]
    assert line.startswith(LINE_PREFIX)
    body = line.removeprefix(LINE_PREFIX)
    said = json.loads(body, object_pairs_hook=unique_members)
    assert body == json.dumps(said, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    assert set(said) == KEYS
    return said


# Which inputs


def inputs_of(monkeypatch: pytest.MonkeyPatch, *arguments: str) -> AdmissionInputs:
    """The inputs a start hands to its decision."""
    given: list[AdmissionInputs] = []

    def admit(inputs: AdmissionInputs, _root: Path | None) -> Any:
        given.append(inputs)
        raise ValueError("stop here")

    monkeypatch.setattr("custos.core.runtime_admission.admit", admit)
    assert main(["start", *arguments]) == 1
    return given[0]


@pytest.mark.parametrize("name", ENVIRONMENT)
def test_each_input_is_read_from_the_environment(monkeypatch, name: str) -> None:
    monkeypatch.setenv(ENVIRONMENT[name], " /given/there ")
    found = asdict(inputs_of(monkeypatch))
    assert str(found.pop(name)) == "/given/there"
    assert set(found.values()) == {None}


@pytest.mark.parametrize("name", OPTIONS)
def test_an_option_goes_before_the_environment(monkeypatch, name: str) -> None:
    monkeypatch.setenv(ENVIRONMENT[name], "/given/there")
    found = asdict(inputs_of(monkeypatch, OPTIONS[name], "/given/here"))
    assert str(found[name]) == "/given/here"


@pytest.mark.parametrize("blank", ["", "  "])
def test_a_blank_input_is_not_given(monkeypatch, blank: str) -> None:
    for variable in ENVIRONMENT.values():
        monkeypatch.setenv(variable, blank)
    assert inputs_of(monkeypatch) == AdmissionInputs()


def test_what_the_runner_is_does_not_fill_in_what_was_admitted(monkeypatch) -> None:
    monkeypatch.setenv("CUSTOS_RUNTIME_IMAGE_DIGEST", "sha256:" + "a" * 64)
    assert inputs_of(monkeypatch) == AdmissionInputs()


@pytest.mark.parametrize("name", ENVIRONMENT)
def test_the_offline_lane_takes_none_of_them(monkeypatch, capsys, seen, name: str) -> None:
    monkeypatch.setenv(ENVIRONMENT[name], "/given")
    assert main(["start", "--reconcile-strategy-id", "example"]) == 1
    said = capsys.readouterr().err
    assert "only to the signed lane" in said
    assert "custos-runtime-admission" not in said
    assert seen == []


# What is said, and when


def test_an_admitted_start_says_so_before_it_reads_a_key(host: Host, monkeypatch, seen) -> None:
    set_environment(monkeypatch, host)
    assert start(host) == 0
    # The second read under the identity lock checks for rotation before vault access.
    assert [name for name, _ in seen] == ["runner.toml", "runner.toml", "vault", "daemon"]
    said = the_line(seen[0][1])
    assert (said["stage"], said["outcome"], said["reason_code"]) == ("receipts", "accepted", None)
    assert said["candidate_digest"] == host.inputs.image_digest
    assert said["revocation_sequence"] == 10
    assert str(host.root) not in seen[0][1]
    decision = seen[-1][1].runtime_admission.decision
    assert decision.accepted
    assert host.written() == 10


def test_a_start_without_the_files_says_so_and_goes_on(host: Host, seen) -> None:
    assert start(host) == 0
    said = the_line(seen[0][1])
    assert (said["outcome"], said["reason_code"]) == ("absent", "inputs_absent")
    assert not seen[-1][1].runtime_admission.decision.accepted


def _signature(host: Host) -> None:
    host.run_promotion["trigger"] = "push"
    host.promote()


def _old(host: Host) -> None:
    host.publish(10, issued=host.now - timedelta(days=9))


def _named(host: Host) -> None:
    host.publish(11, "candidate_digest")


def _incomplete(host: Host) -> None:
    host.inputs.revocation_list.unlink()


@pytest.mark.parametrize(
    ("change", "code", "kind"),
    [
        (_signature, "promotion_identity_mismatch", "invalid"),
        (_old, "revocation_list_expired", "aged"),
        (_named, "revoked_candidate_digest", "revoked"),
        (_incomplete, "input_missing_revocation_list", "incomplete"),
    ],
)
def test_a_refused_admission_does_not_end_the_start(
    host: Host, monkeypatch, seen, change, code: str, kind: str
) -> None:
    change(host)
    set_environment(monkeypatch, host)
    assert start(host) == 0
    said = the_line(seen[0][1])
    assert (said["outcome"], said["reason_code"], said["reason_class"]) == ("refused", code, kind)
    assert seen[-1][1].runtime_admission.decision.reason_code == code


def test_the_files_need_somewhere_to_remember_the_list(host: Host, monkeypatch, seen) -> None:
    set_environment(monkeypatch, host)
    arguments = ["--runner-toml", str(host.state_root / "runner.toml")]
    assert main(["start", "--enabled-mode", "sandbox", *arguments]) == 0
    assert the_line(seen[0][1])["reason_code"] == "production_state_root_required"


def test_an_error_nobody_expected_refuses_live_and_not_the_start(
    host: Host, monkeypatch, seen
) -> None:
    def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("a secret detail")

    monkeypatch.setattr("custos.core.runtime_admission.read_promotion", broken)
    set_environment(monkeypatch, host)
    assert start(host) == 0
    assert the_line(seen[0][1])["reason_code"] == "admission_internal_error"
    assert "secret detail" not in seen[0][1]


def test_the_line_is_said_also_when_the_runner_was_never_enrolled(
    host: Host, monkeypatch, capsys
) -> None:
    set_environment(monkeypatch, host)
    (host.state_root / "runner.toml").unlink()
    assert start(host) == 1
    said = capsys.readouterr().err
    assert the_line(said)["outcome"] == "accepted"
    assert "Runner startup authority check failed" in said.splitlines()[-1]


def _open_root(host: Host) -> list[str]:
    host.state_root.chmod(0o777)
    return []


def _linked_root(host: Host) -> list[str]:
    real = host.state_root.rename(host.root / "real")
    host.state_root.symlink_to(real)
    return []


def _no_root(host: Host) -> list[str]:
    host.state_root.rename(host.root / "moved")
    return []


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda _host: ["--no-such-option"], 2),
        (lambda _host: ["--reconcile-strategy-id", "x", "--native-runtime-bundle", "/b"], 1),
        (lambda _host: ["--external-source-authorization", "/a"], 1),
        (_open_root, 1),
        (_linked_root, 1),
        (_no_root, 1),
    ],
    ids=["option", "offline bundle", "source options", "open root", "linked root", "no root"],
)
def test_a_start_that_ends_before_the_decision_says_no_line(
    host: Host, monkeypatch, capsys, seen, change, code: int
) -> None:
    set_environment(monkeypatch, host)
    arguments = change(host)
    try:
        ended = start(host, *arguments)
    except SystemExit as stopped:
        ended = stopped.code
    assert ended == code
    assert "custos-runtime-admission" not in capsys.readouterr().err
    assert seen == []
