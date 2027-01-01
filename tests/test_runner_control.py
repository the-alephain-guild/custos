"""The running daemon's local control entry, and the command line that uses it."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import threading
from uuid import UUID, uuid4

import pytest
from structlog.testing import capture_logs

from custos.cli.subcommands import _build_parser, control
from custos.core import runner_control
from custos.core.runner_control import (
    ControlOutcomeUnknown,
    ControlRefused,
    ControlUnavailable,
    RunnerControlServer,
    control_address,
    send_command,
)

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="requires Linux abstract sockets")


@pytest.fixture
def address(tmp_path):
    return control_address(tmp_path / f"{uuid4()}.db")


async def ask(address, command="echo", arguments=None, **options):
    return await asyncio.to_thread(send_command, address, command, arguments or {}, **options)


async def raw(address, data):
    reader, writer = await asyncio.open_unix_connection(address)
    writer.write(data)
    writer.write_eof()
    answer = await reader.read()
    writer.close()
    return answer


async def echo(arguments):
    return {"seen": dict(arguments)}


def serving(address, body, **handlers):
    async def run():
        server = RunnerControlServer(address, handlers or {"echo": echo})
        await server.start()
        try:
            return await body(server)
        finally:
            await server.close()

    return asyncio.run(asyncio.wait_for(run(), 10))


@linux_only
def test_a_command_reaches_its_handler_and_the_answer_comes_back(address):
    async def body(_server):
        return await ask(address, arguments={"generation": 3, "reason": "核对过"})

    assert serving(address, body) == {"seen": {"generation": 3, "reason": "核对过"}}


@linux_only
def test_the_entry_has_no_path_and_belongs_to_one_state_store(tmp_path):
    first, again = control_address(tmp_path / "a.db"), control_address(tmp_path / "x/../a.db")
    assert first == again != control_address(tmp_path / "b.db")
    assert first[0] == "\0"
    assert len(first) < 108

    async def body(_server):
        return list(tmp_path.iterdir())

    assert serving(first, body) == []


def test_another_platform_is_refused_by_name(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(ControlUnavailable, match="requires Linux abstract sockets"):
        control_address(tmp_path / "a.db")


@linux_only
def test_without_a_running_daemon_nothing_is_sent(address):
    with pytest.raises(ControlUnavailable):
        send_command(address, "echo", {})


@linux_only
def test_a_second_daemon_cannot_take_the_same_entry(address):
    async def body(_server):
        with pytest.raises(OSError):
            await RunnerControlServer(address, {}).start()

    serving(address, body)


@linux_only
def test_a_caller_of_another_user_gets_no_answer_and_runs_nothing(address, monkeypatch):
    ran = []

    async def handler(arguments):
        ran.append(arguments)
        return {}

    request = b'{"revision":1,"command":"echo","arguments":{}}\n'

    async def body(_server):
        monkeypatch.setattr(runner_control, "_peer", lambda _socket: (1, os.geteuid() + 1))
        try:
            return await raw(address, request)
        except ConnectionResetError:
            return b""

    assert serving(address, body, echo=handler) == b""
    assert ran == []


@linux_only
def test_the_command_line_sends_nothing_to_an_entry_another_user_holds(address, monkeypatch):
    received = []
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(address)
        listener.listen()

        def accept():
            connection, _ = listener.accept()
            with connection:
                received.append(connection.recv(100))

        thread = threading.Thread(target=accept)
        thread.start()
        monkeypatch.setattr(runner_control, "_peer", lambda _socket: (1, os.geteuid() + 1))
        with pytest.raises(ControlUnavailable, match="another user"):
            send_command(address, "echo", {"reason": "x"})
        thread.join(5)
    assert received == [b""]


@linux_only
def test_the_kernel_names_the_real_caller(address):
    async def body(_server):
        with socket.socket(socket.AF_UNIX) as connection:
            await asyncio.to_thread(connection.connect, address)
            return runner_control._peer(connection)

    assert serving(address, body) == (os.getpid(), os.geteuid())


@linux_only
def test_a_refusal_keeps_its_code_and_message(address):
    async def refuse(_arguments):
        raise ControlRefused("takeover_in_progress", "a takeover is running")

    async def body(_server):
        await ask(address)

    with pytest.raises(ControlRefused, match="a takeover is running") as refused:
        serving(address, body, echo=refuse)
    assert refused.value.code == "takeover_in_progress"


@linux_only
def test_an_unknown_command_is_refused(address):
    async def body(_server):
        await ask(address, "other")

    with pytest.raises(ControlRefused) as refused:
        serving(address, body)
    assert refused.value.code == "control_command_unknown"


@linux_only
def test_a_failed_handler_is_reported_as_unknown_and_the_entry_lives_on(address):
    async def fail(_arguments):
        raise RuntimeError("secret detail")

    async def body(_server):
        with pytest.raises(ControlOutcomeUnknown) as unknown:
            await ask(address, "fail")
        assert "secret" not in str(unknown.value)
        return await ask(address)

    with capture_logs() as events:
        assert serving(address, body, fail=fail, echo=echo) == {"seen": {}}
    # The caller learns nothing of the cause, so the runner's own log has to hold it.
    failed = [row for row in events if row["event"] == "runner_control_command_failed"]
    assert len(failed) == 1 and failed[0]["log_level"] == "error"


@linux_only
def test_an_answer_that_never_comes_is_unknown(address):
    release = asyncio.Event()

    async def slow(_arguments):
        await release.wait()
        return {}

    async def body(_server):
        with pytest.raises(ControlOutcomeUnknown):
            await ask(address, timeout=0.1)
        release.set()

    serving(address, body, echo=slow)


@linux_only
@pytest.mark.parametrize(
    "answer",
    [
        b"",
        b"[]\n",
        b'{"ok":true}\n',
        b'{"ok":true,"result":[]}\n',
        b'{"code":"no","message":"no"}\n',
        b'{"ok":0,"code":"no","message":"no"}\n',
        b'{"ok":false,"code":5,"message":"no"}\n',
        b'{"ok":false,"code":"no"}\n',
        b'{"ok":true,"result":{}}',
    ],
)
def test_an_answer_that_says_nothing_clear_is_unknown(address, answer):
    async def body():
        async def reply(reader, writer):
            await reader.readline()
            writer.write(answer)
            writer.close()

        async with await asyncio.start_unix_server(reply, path=address):
            with pytest.raises(ControlOutcomeUnknown):
                await ask(address)

    asyncio.run(body())


@linux_only
def test_an_accepted_command_finishes_before_the_entry_closes(address):
    done = []

    async def body(server):
        started = asyncio.Event()

        async def slow(_arguments):
            started.set()
            await asyncio.sleep(0.05)
            done.append(True)
            return {"done": True}

        server._handlers["slow"] = slow
        asked = asyncio.create_task(ask(address, "slow"))
        await started.wait()
        await server.close()
        assert done == [True]
        with pytest.raises(ControlUnavailable):
            await ask(address)
        return await asked

    assert serving(address, body) == {"done": True}


@linux_only
@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"{}\n",
        b"[]\n",
        b"not json\n",
        b'{"revision":1,"command":"echo","arguments":{}}',
        b'{"revision":1,"command":"echo","arguments":[]}\n',
        b'{"revision":1,"command":5,"arguments":{}}\n',
        b'{"revision":true,"command":"echo","arguments":{}}\n',
        b'{"revision":1,"command":"echo","arguments":{},"more":1}\n',
        b"x" * (2 * runner_control.MAX_MESSAGE_BYTES) + b"\n",
    ],
)
def test_anything_but_a_whole_request_runs_nothing(address, data):
    ran = []

    async def handler(arguments):
        ran.append(arguments)
        return {}

    async def body(_server):
        return json.loads(await raw(address, data))

    assert serving(address, body, echo=handler)["code"] == "control_request_invalid"
    assert ran == []


@linux_only
def test_another_revision_is_refused_by_name(address):
    async def body(_server):
        return json.loads(await raw(address, b'{"revision":2,"command":"echo","arguments":{}}\n'))

    assert serving(address, body)["code"] == "control_revision_unsupported"


@linux_only
def test_a_silent_caller_does_not_hold_the_entry(address, monkeypatch):
    monkeypatch.setattr(runner_control, "READ_TIMEOUT_SECS", 0.05)

    async def body(_server):
        reader, writer = await asyncio.open_unix_connection(address)
        answer = json.loads(await reader.read())
        writer.close()
        return answer["code"]

    assert serving(address, body) == "control_request_invalid"


def test_a_message_too_long_is_never_sent(tmp_path):
    with pytest.raises(ValueError, match="too long"):
        send_command("\0unused", "echo", {"reason": "x" * runner_control.MAX_MESSAGE_BYTES})


def test_a_refusal_needs_a_closed_code():
    with pytest.raises(ValueError, match="closed code"):
        ControlRefused("Not Closed", "x")


INSTANCE = UUID(int=7)
WHO = ["--operator", "ops", "--reason", "checked"]
TARGET = ["--deployment-instance-id", str(INSTANCE), "--generation", "2"]


def run(argv, tmp_path):
    args = _build_parser().parse_args(
        ["control", *argv, "--runner-fact-outbox", str(tmp_path / "s.db")]
    )
    return args.handler(args)


@pytest.mark.parametrize(
    ("argv", "command", "sent"),
    [
        (
            ["release-reduce-only", *TARGET, "--takeover-id", "t-1"],
            "release_reduce_only",
            {"takeover_id": "t-1"},
        ),
        (
            ["reset-drawdown-peak", *TARGET, "--stopped-at", "2026-12-24T03:00:00Z"],
            "reset_drawdown_peak",
            {"stopped_at": "2026-12-24T03:00:00Z"},
        ),
        (["plan-restart", "--cause", "host_maintenance"], "plan_restart", None),
    ],
)
def test_each_command_sends_what_it_names(argv, command, sent, tmp_path, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(control, "control_address", lambda path: path.name)
    monkeypatch.setattr(control, "send_command", lambda *call: calls.append(call) or {"state": "x"})
    assert run([*argv, *WHO], tmp_path) == 0
    who = {"operator": "ops", "reason": "checked"}
    expected = (
        {"cause": "host_maintenance", **who}
        if sent is None
        else {"deployment_instance_id": str(INSTANCE), "generation": 2, **sent, **who}
    )
    assert calls == [("s.db", command, expected)]
    assert json.loads(capsys.readouterr().out) == {"state": "x"}


def test_entering_needs_no_generation_and_showing_needs_nothing(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(control, "control_address", lambda path: path.name)
    monkeypatch.setattr(control, "send_command", lambda *call: calls.append(call[1:]) or {})
    assert run(["enter-reduce-only", *TARGET[:2], *WHO], tmp_path) == 0
    assert run(["show"], tmp_path) == 0
    who = {"operator": "ops", "reason": "checked"}
    assert calls == [
        ("enter_reduce_only", {"deployment_instance_id": str(INSTANCE), **who}),
        ("show", {}),
    ]


@pytest.mark.parametrize(
    "argv",
    [
        ["release-reduce-only", *TARGET, *WHO],
        ["release-reduce-only", *TARGET, "--takeover-id", "t-1", "--operator", "ops"],
        ["release-reduce-only", *TARGET, "--takeover-id", "t-1", "--reason", "checked"],
        ["release-reduce-only", *TARGET[:2], "--takeover-id", "t-1", *WHO],
        ["release-reduce-only", *TARGET[:3], "0", "--takeover-id", "t-1", *WHO],
        ["plan-restart", "--cause", "because", *WHO],
        ["enter-reduce-only", *TARGET[:2]],
        [],
    ],
)
def test_a_command_without_what_it_needs_is_not_sent(argv, tmp_path, monkeypatch):
    monkeypatch.setattr(control, "send_command", lambda *_call: pytest.fail("sent"))
    with pytest.raises(SystemExit):
        run(argv, tmp_path)


@pytest.mark.parametrize(
    ("error", "status", "words"),
    [
        (ControlUnavailable("no runner"), 1, "nothing was changed: no runner"),
        (ControlRefused("stale_takeover", "not this one"), 1, "nothing was changed: not this one"),
        (ControlOutcomeUnknown("no answer"), 2, "it may have taken effect"),
    ],
)
def test_the_command_line_says_whether_anything_changed(
    error, status, words, tmp_path, monkeypatch, capsys
):
    def fail(*_call):
        raise error

    monkeypatch.setattr(control, "control_address", lambda path: path.name)
    monkeypatch.setattr(control, "send_command", fail)
    argv = ["plan-restart", "--cause", "host_maintenance", *WHO]
    assert run(argv, tmp_path) == status
    assert words in capsys.readouterr().err


@pytest.mark.parametrize("working", [None, 0, 2])
def test_enter_reports_orders_separately_from_the_hold(tmp_path, monkeypatch, capsys, working):
    result = {"changed": True, "takeover_id": str(uuid4()), "orders_that_could_still_add": working}
    monkeypatch.setattr(control, "control_address", lambda path: path.name)
    monkeypatch.setattr(control, "send_command", lambda *_: result)
    assert run(["enter-reduce-only", *TARGET[:2], *WHO], tmp_path) == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == result
    if working == 0:
        assert output.err == ""
    else:
        assert "check open orders at the venue" in output.err


def test_show_warns_only_when_the_local_hold_has_no_record(tmp_path, monkeypatch, capsys):
    item = {
        "deployment_instance_id": str(INSTANCE),
        "reduce_only": None,
        "new_exposure_refused_by": ["breaker_frozen"],
    }
    result = {"deployments": [item]}
    monkeypatch.setattr(control, "control_address", lambda path: path.name)
    monkeypatch.setattr(control, "send_command", lambda *_: result)
    assert run(["show"], tmp_path) == 0
    assert capsys.readouterr().err == ""
    item["new_exposure_refused_by"].append("reduce_only")
    assert run(["show"], tmp_path) == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == result
    assert "before restarting" in output.err
    item["reduce_only"] = {"cause": "operator", "takeover_id": str(uuid4())}
    assert run(["show"], tmp_path) == 0
    assert capsys.readouterr().err == ""
