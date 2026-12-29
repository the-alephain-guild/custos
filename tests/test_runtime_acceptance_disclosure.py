"""Nothing of the strategy in a fixture set reaches the public log or the result."""

from __future__ import annotations

import dataclasses
import io
import json
import re
import sys
import threading
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest

from acceptance.runtime import __main__ as program
from acceptance.runtime import disclosure, fixtures, wire
from tests import _runtime_acceptance_fixtures as local

SECRET = "entry = close > highest(high, 37) * 1.0042"
SHORT = "n = 37"
SOURCE = local.MODULE + f"\n\ndef signal(bar):\n    {SECRET}\n    {SHORT}\n".encode()
SETTING = {"private_multiplier": 4.217, "private_period": 143}


@pytest.fixture
def private(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, str]:
    monkeypatch.setattr(local, "MODULE", SOURCE)
    return tmp_path / "layout", local.build(tmp_path / "layout")


@pytest.fixture(autouse=True)
def _imports_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    """The program forbids importing the runner for the rest of its process."""
    monkeypatch.setattr(sys, "meta_path", [*sys.meta_path])


def test_the_strategy_is_masked_wherever_it_appears_in_a_text(private: tuple[Path, str]) -> None:
    curtain = disclosure.Curtain(fixtures.read(*private))
    for text in (
        SECRET,
        f'File "runtime.py", line 31, in signal\n    {SECRET}\n',
        f"RuntimeError: {SECRET[4:30]}",
        repr(SOURCE),
        json.dumps({"error": f"bad line: {SECRET}"}),
        f"    {SHORT}\n",
    ):
        masked = curtain.mask(text)
        assert disclosure.WITHHELD in masked, text
        for at in range(len(SECRET) - 16):
            assert SECRET[at : at + 16] not in masked, text
        assert SHORT not in masked
    for text in ("two deliveries, one signed applied fact", "RunnerError: not ready in 30s\n"):
        assert curtain.mask(text) == text


def test_the_settings_in_a_signed_command_are_masked(private: tuple[Path, str]) -> None:
    found = fixtures.read(*private)
    case = found["start"]
    envelope = json.loads(case.envelope)
    event = json.loads(wire.b64url_decode(envelope["event_bytes"]))
    event["payload"]["deployment_spec"]["strategy_config"] = SETTING
    envelope["event_bytes"] = wire.b64url(wire.canonical(event))
    changed = dataclasses.replace(case, envelope=json.dumps(envelope).encode())
    curtain = disclosure.Curtain(
        dataclasses.replace(found, cases={**found.cases, "start": changed})
    )
    for text in (json.dumps(SETTING), json.dumps(SETTING, separators=(",", ":"))):
        assert "4.217" not in curtain.mask(f"refused: {text}")
        assert "143" not in curtain.mask(f"refused: {text}")


def test_a_runner_log_is_summarised_by_name_only() -> None:
    log = "\n".join(
        (
            "Traceback (most recent call last):",
            f"    {SECRET}",
            json.dumps({"event": "start", "level": "info", "error": SECRET}),
            json.dumps({"event": "done", "reason_code": SECRET}),
        )
    )
    assert disclosure.summary(log) == (
        "event=start level=info; event=done reason_code=[withheld] (2 other lines withheld)"
    )
    assert disclosure.summary("") == "nothing (0 other lines withheld)"


def test_the_program_quotes_no_log_of_a_running_strategy() -> None:
    for path in ("runner.py", "scenarios.py"):
        source = (Path(program.__file__).parent / path).read_text()
        quoted = [line for line in source.splitlines() if re.search(r"\{[^}]*logs\(\)", line)]
        assert all("summary(" in line for line in quoted), quoted


def _arguments(layout: Path, digest: str, output: Path) -> list[str]:
    pairs = {
        "image": "example@sha256:" + "1" * 64,
        "index-digest": "sha256:" + "1" * 64,
        "source-revision": "4" * 40,
        "fixture-layout": str(layout),
        "fixture-digest": digest,
        "broker-image": "nats",
        "run-id": "local",
        "output": str(output),
    }
    return [part for name, value in pairs.items() for part in (f"--{name}", value)]


def _docker(*arguments: str, **options: Any) -> Any:
    answer = (
        [{"Os": "linux", "Architecture": "amd64"}]
        if arguments[0] == "image"
        else {"Version": "28", "KernelVersion": "6"}
    )
    return type("Done", (), {"stdout": json.dumps(answer).encode()})()


@pytest.mark.parametrize("where", ["scenario", "program", "thread"])
def test_no_failure_carries_the_strategy_into_the_log_or_the_result(
    where: str,
    private: tuple[Path, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Also one that quotes the strategy's own source, on every way out."""
    reached = []

    def leak() -> None:
        reached.append(where)
        print(f"debug: {SECRET}")
        raise RuntimeError(f"cannot run\n    {SECRET}\n    {SHORT}")

    def group(prepared: Any, note: Any) -> Any:
        note("one", f"saw {SECRET}")
        if where == "thread":
            thread = threading.Thread(target=leak)
            thread.start()
            thread.join()
        yield "one"
        leak()

    monkeypatch.setattr(program, "docker", _docker)
    monkeypatch.setattr(program, "bench", lambda subject: nullcontext(None))
    monkeypatch.setattr(program, "GROUPS", {group: ("one", "two")})
    monkeypatch.setattr(program, "SCENARIOS", {"one": "", "two": ""})
    monkeypatch.setattr(threading, "excepthook", threading.__excepthook__)
    if where == "program":
        monkeypatch.setattr(program, "run", lambda *args, **options: leak())
    output = tmp_path / "result.json"
    before = sys.stdout, sys.stderr
    assert program.main(_arguments(*private, output)) == 1
    assert (sys.stdout, sys.stderr) == before
    shown = capfd.readouterr()
    public = shown.out + shown.err + (output.read_text() if output.exists() else "")
    assert reached and output.exists() is (where != "program")
    assert "RuntimeError: cannot run" in public and disclosure.WITHHELD in public
    assert SHORT not in public
    for at in range(len(SECRET) - 16):
        assert SECRET[at : at + 16] not in public


def test_a_line_is_masked_also_when_it_is_written_in_pieces(private: tuple[Path, str]) -> None:
    shown = io.StringIO()
    screen = disclosure.Screen(shown, disclosure.Curtain(fixtures.read(*private)))
    for piece in (SECRET[:9], SECRET[9:], " end\nplain", " rest"):
        screen.write(piece)
    screen.finish()
    assert shown.getvalue() == "[withheld] end\nplain rest"
