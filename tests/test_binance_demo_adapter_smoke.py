"""The Binance Demo adapter smoke: which hosts it lets through, and when it stops.

Nothing here reaches the network: the proxy is tested between two loopback sockets.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat

import pytest

from scripts.binance_demo_adapter_smoke import (
    DEMO_FUTURES_HOSTS,
    STEPS,
    DemoOnlyProxy,
    Flow,
    Record,
    account_facts,
    main,
)


async def _ask(address: str, request: bytes) -> tuple[bytes, asyncio.StreamReader, object]:
    reader, writer = await asyncio.open_connection("127.0.0.1", int(address.rsplit(":", 1)[1]))
    writer.write(request)
    await writer.drain()
    return await reader.readuntil(b"\r\n\r\n"), reader, writer


async def _echo_server(seen: list[bytes] | None = None) -> asyncio.Server:
    async def serve(reader, writer) -> None:
        while data := await reader.read(1024):
            if seen is not None:
                seen.append(data)
            writer.write(data)
            await writer.drain()
        writer.close()

    return await asyncio.start_server(serve, "127.0.0.1", 0)


def _port(server: asyncio.Server) -> int:
    return server.sockets[0].getsockname()[1]


@pytest.mark.parametrize(
    "target",
    [
        "fapi.binance.com:443",
        "fstream.binance.com:443",
        "testnet.binancefuture.com:443",
        "demo-fapi.binance.com.example.org:443",
        "demo-fapi.binance.com:80",
        "demo-fapi.binance.com",
    ],
)
async def test_every_host_but_demo_is_refused_before_a_connection(
    monkeypatch, capsys, target: str
) -> None:
    proxy = DemoOnlyProxy(Record(None))

    async def _never(_host: str):
        raise AssertionError("the proxy opened a connection")

    monkeypatch.setattr(proxy, "_open", _never)
    address = await proxy.start()
    answer, _, writer = await _ask(address, f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
    writer.close()
    await proxy.stop()

    assert answer.startswith(b"HTTP/1.1 403")
    assert sum(proxy.refused.values()) == 1
    assert not proxy.reached
    assert "host_refused" in capsys.readouterr().out


async def test_a_request_that_is_not_a_tunnel_is_refused() -> None:
    proxy = DemoOnlyProxy(Record(None))
    address = await proxy.start()
    answer, _, writer = await _ask(
        address, b"GET http://demo-fapi.binance.com/fapi/v1/time HTTP/1.1\r\n\r\n"
    )
    writer.close()
    await proxy.stop()

    assert answer.startswith(b"HTTP/1.1 403")
    assert not proxy.reached


async def test_an_allowed_host_gets_a_tunnel_and_is_counted() -> None:
    venue = await _echo_server()
    port = _port(venue)
    proxy = DemoOnlyProxy(Record(None), allowed=frozenset({"localhost"}), port=port)
    address = await proxy.start()
    answer, reader, writer = await _ask(
        address, f"CONNECT localhost:{port} HTTP/1.1\r\n\r\n".encode()
    )
    writer.write(b"through")
    echoed = await reader.readexactly(7)
    writer.close()
    await proxy.stop()
    venue.close()

    assert answer.startswith(b"HTTP/1.1 200")
    assert echoed == b"through"
    assert proxy.reached == {"localhost": 1}
    assert not proxy.refused


async def test_the_operators_proxy_is_the_way_out_when_one_is_named() -> None:
    asked: list[bytes] = []

    async def operator(reader, writer) -> None:
        asked.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
        writer.write(await reader.readexactly(4))
        await writer.drain()
        writer.close()

    way_out = await asyncio.start_server(operator, "127.0.0.1", 0)
    proxy = DemoOnlyProxy(
        Record(None), upstream=f"http://name:se%40cret@127.0.0.1:{_port(way_out)}"
    )
    address = await proxy.start()
    answer, reader, writer = await _ask(
        address, b"CONNECT demo-fapi.binance.com:443 HTTP/1.1\r\n\r\n"
    )
    writer.write(b"ping")
    echoed = await reader.readexactly(4)
    writer.close()
    await proxy.stop()
    way_out.close()

    assert answer.startswith(b"HTTP/1.1 200")
    assert echoed == b"ping"
    assert asked[0].startswith(b"CONNECT demo-fapi.binance.com:443 HTTP/1.1\r\n")
    assert b"Proxy-Authorization: Basic bmFtZTpzZUBjcmV0\r\n" in asked[0]


async def test_a_way_out_that_refuses_is_not_a_reached_host() -> None:
    async def operator(reader, writer) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
        await writer.drain()
        writer.close()

    way_out = await asyncio.start_server(operator, "127.0.0.1", 0)
    proxy = DemoOnlyProxy(Record(None), upstream=f"http://127.0.0.1:{_port(way_out)}")
    address = await proxy.start()
    answer, _, writer = await _ask(address, b"CONNECT demo-fapi.binance.com:443 HTTP/1.1\r\n\r\n")
    writer.close()
    await proxy.stop()
    way_out.close()

    assert answer.startswith(b"HTTP/1.1 502")
    assert not proxy.reached


def _flow() -> Flow:
    return Flow(Record(None))


def test_the_round_runs_once_through_every_step() -> None:
    flow = _flow()
    actions = []

    def step(answer) -> None:
        answer()
        actions.append(flow.next_action())

    step(flow.priced)
    step(lambda: flow.accepted("rest"))
    step(flow.queried)
    step(lambda: flow.canceled("rest"))
    step(lambda: flow.filled("enter", complete=True))
    step(lambda: flow.filled("close", complete=True))

    assert actions == ["rest", "query", "cancel", "enter", "close", None]
    assert flow.done == list(STEPS)
    assert flow.finished
    assert flow.failure is None


def test_a_later_price_or_a_partial_fill_starts_nothing_twice() -> None:
    flow = _flow()
    flow.priced()
    assert flow.next_action() == "rest"
    flow.priced()
    assert flow.next_action() is None

    flow.accepted("rest")
    flow.queried()
    flow.canceled("rest")
    assert flow.next_action() == "enter"
    flow.filled("enter", complete=False)
    assert flow.next_action() is None
    flow.filled("enter", complete=True)
    assert flow.next_action() == "close"


@pytest.mark.parametrize(
    "surprise",
    [
        lambda flow: flow.refused("rest", "-2015"),
        lambda flow: flow.filled("rest", complete=True),
        lambda flow: flow.canceled("rest"),
    ],
)
def test_an_unexpected_answer_ends_the_round(surprise) -> None:
    flow = _flow()
    flow.priced()
    surprise(flow)

    assert flow.finished
    assert flow.failure is not None
    assert flow.next_action() is None
    flow.accepted("rest")
    assert flow.done == []


def test_without_send_nothing_is_opened(capsys) -> None:
    assert main([]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["dry_run"] is True
    assert set(printed["hosts_allowed"]) == DEMO_FUTURES_HOSTS


@pytest.mark.parametrize(
    "arguments",
    [
        ["--send"],
        ["--send", "--i-understand-this-sends-orders"],
        ["--send", "--i-understand-this-sends-orders", "--key-id", "demo", "--tenant-id", "t"],
        ["--read-account"],
    ],
)
def test_a_send_that_is_not_fully_named_is_refused(capsys, arguments: list[str]) -> None:
    assert main(arguments) == 2
    assert json.loads(capsys.readouterr().out)["outcome"] == "refused"


def test_the_account_number_is_said_to_be_readable_and_never_shown() -> None:
    facts = account_facts(
        {"dualSidePosition": False, "multiAssetsMargin": True}, {"uid": 354937868}
    )

    assert facts == {
        "account_number_readable": True,
        "one_way_positions": True,
        "single_asset_margin": False,
    }


@pytest.mark.parametrize("spot", [None, {}, {"uid": None}, {"uid": "354937868"}, {"uid": 0}])
def test_an_account_number_that_is_not_there_is_not_readable(spot) -> None:
    facts = account_facts(None, spot)

    # A mode that was not read is not taken for the one that is wanted.
    assert not any(facts.values())


def test_a_result_file_is_never_overwritten(capsys, tmp_path) -> None:
    result = tmp_path / "result.jsonl"
    result.write_text("kept", encoding="utf-8")
    code = main(
        [
            "--send",
            "--i-understand-this-sends-orders",
            "--key-id",
            "demo",
            "--tenant-id",
            "t",
            "--result-file",
            str(result),
        ]
    )

    assert code == 2
    assert result.read_text(encoding="utf-8") == "kept"


def test_a_send_without_the_confirmation_is_refused_before_anything_is_made(
    capsys, monkeypatch, tmp_path
) -> None:
    async def unexpected(*_args):
        raise AssertionError("it traded without the confirmation")

    monkeypatch.setattr("scripts.binance_demo_adapter_smoke._send", unexpected)
    result = tmp_path / "result.jsonl"
    named = ["--key-id", "k", "--tenant-id", "t", "--result-file", str(result)]
    assert main(["--send", *named]) == 2
    printed = json.loads(capsys.readouterr().out)
    assert printed["outcome"] == "refused"
    assert "--i-understand-this-sends-orders" in printed["reason"]
    assert not result.exists()


@pytest.mark.parametrize("umask", [0o000, 0o022, 0o077])
def test_a_result_file_is_its_owners_alone(tmp_path, umask: int) -> None:
    path = tmp_path / "result.jsonl"
    before = os.umask(umask)
    try:
        record = Record(path)
        record.write("step", name="fixture")
        record.close()
    finally:
        os.umask(before)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
