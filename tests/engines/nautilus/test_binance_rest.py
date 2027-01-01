"""What one request to Binance comes back as, over a real connection to a local server."""

from __future__ import annotations

import http.client
import socket
import threading
import time
import urllib.parse
from collections.abc import Callable
from typing import Any

import pytest

from custos.core.venue_proxy import VenueProxy
from custos.engines.nautilus import binance_rest
from custos.engines.nautilus.binance_account_reader import BinanceAccountReader
from custos.engines.nautilus.binance_ledger import sign_request
from custos.engines.nautilus.binance_rest import (
    BinanceNotOffered,
    BinanceReads,
    BinanceRefused,
    BinanceRestClient,
    BinanceRestError,
    BinanceTimeout,
    BinanceUnavailable,
    RestAnswer,
    RestLimits,
)

KEY = {"api_key": "the-key", "api_secret": "the-secret"}
LIMITS = RestLimits(connect_secs=2, read_secs=2, total_secs=2, receive_window_ms=3000)
DATE = "Thu, 24 Dec 2026 10:00:00 GMT"
DATE_MS = 1_798_106_400_000


def answer(body: str = "{}", status: str = "200 OK", *headers: str) -> bytes:
    lines = [f"HTTP/1.1 {status}", f"Content-Length: {len(body)}", f"Date: {DATE}", *headers]
    return "\r\n".join([*lines, "", body]).encode()


class Server:
    """Answers each connection the way ``script`` says, and keeps what it was asked."""

    def __init__(self, script: Callable[[socket.socket], None] | bytes) -> None:
        self.script = script
        self.asked: list[bytes] = []
        self.hosts: list[tuple[str, float]] = []
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self._closed = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                peer, _ = self._listener.accept()
            except OSError:
                return
            with peer:
                asked = b""
                while b"\r\n\r\n" not in asked:
                    received = peer.recv(65536)
                    if not received:
                        break
                    asked += received
                self.asked.append(asked)
                try:
                    if isinstance(self.script, bytes):
                        peer.sendall(self.script)
                    else:
                        self.script(peer)
                except OSError:
                    pass

    def wait(self) -> None:
        self._closed.wait(10)

    def connect(self, host: str, timeout: float) -> http.client.HTTPConnection:
        self.hosts.append((host, timeout))
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)

    def close(self) -> None:
        self._closed.set()
        self._listener.close()

    def request(self) -> tuple[str, str, dict[str, str], dict[str, str]]:
        """The method, path, parameters and headers of the only request."""
        (asked,) = self.asked
        first, *lines = asked.decode().split("\r\n\r\n")[0].split("\r\n")
        method, target, _ = first.split(" ")
        path, _, query = target.partition("?")
        return (
            method,
            path,
            dict(urllib.parse.parse_qsl(query, strict_parsing=bool(query))),
            {name.lower(): value for name, value in (line.split(": ", 1) for line in lines)},
        )


@pytest.fixture
def serve():
    servers: list[Server] = []

    def start(script: Callable[[Server, socket.socket], None] | bytes) -> Server:
        server = Server(b"" if callable(script) else script)
        if callable(script):
            server.script = lambda peer: script(server, peer)
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.close()


def client(server: Server, mode: str = "live", limits: RestLimits = LIMITS, **more: Any):
    more.setdefault("credential", KEY)
    ticks = iter(range(5_000, 6_000))
    return BinanceRestClient(
        trading_mode=mode,
        limits=limits,
        connection=server.connect,
        clock_ms=lambda: next(ticks),
        **more,
    )


def send(server: Server, **more: Any) -> RestAnswer:
    return client(server, **more).send("GET", "/fapi/v1/order", {"symbol": "BTCUSDT"})


def test_a_signed_request_is_signed_over_exactly_what_is_sent(serve) -> None:
    server = serve(answer('{"a":1}', "200 OK", "X-MBX-USED-WEIGHT-1M: 17"))
    found = send(server)

    method, path, parameters, headers = server.request()
    assert (method, path) == ("GET", "/fapi/v1/order")
    signature = parameters.pop("signature")
    assert parameters == {"symbol": "BTCUSDT", "recvWindow": "3000", "timestamp": "5000"}
    signed = b"symbol=BTCUSDT&recvWindow=3000&timestamp=5000"
    assert signature == sign_request("HMAC", "the-secret", signed)
    assert headers["x-mbx-apikey"] == "the-key"
    assert found == RestAnswer({"a": 1}, DATE_MS, 5000, 5001, 17)


def test_a_public_request_carries_no_key(serve) -> None:
    server = serve(answer("[]"))
    found = client(server).send("GET", "/fapi/v1/time", {}, signed=False)

    method, path, parameters, headers = server.request()
    assert (method, path, parameters) == ("GET", "/fapi/v1/time", {})
    assert "x-mbx-apikey" not in headers
    assert (found.payload, found.used_weight) == ([], None)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/fapi/v1/order"),
        ("DELETE", "/fapi/v1/order"),
        ("POST", "/fapi/v1/countdownCancelAll"),
    ],
)
def test_an_order_is_placed_and_cancelled_with_the_same_client(serve, method, path) -> None:
    server = serve(answer())
    client(server).send(method, path, {"symbol": "BTCUSDT"})

    assert server.request()[:2] == (method, path)
    assert server.request()[2]["symbol"] == "BTCUSDT"


@pytest.mark.parametrize("mode", ["testnet", "live"])
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/sapi/v1/capital/withdraw/apply"),
        ("POST", "/sapi/v1/asset/transfer"),
        ("POST", "/api/v3/order"),
        ("POST", "/fapi/v1/leverage"),
        ("POST", "/fapi/v1/order/"),
        ("POST", "/fapi/v1/order?x=1"),
        ("POST", "/fapi/v1/../../sapi/v1/capital/withdraw/apply"),
        ("POST", "/fapi/v1/batchOrders"),
        ("POST", "/fapi/v1/algoOrder"),
        ("PUT", "/fapi/v1/order"),
        ("DELETE", "/fapi/v1/allOpenOrders"),
        ("DELETE", "/fapi/v1/countdownCancelAll"),
        ("post", "/fapi/v1/order"),
        ("PATCH", "/fapi/v1/order"),
    ],
)
def test_nothing_else_is_ever_written(serve, mode, method, path) -> None:
    server = serve(answer())
    with pytest.raises(ValueError, match="does not send"):
        client(server, mode).send(method, path, {})

    assert server.hosts == []


def test_what_only_reads_cannot_write(serve) -> None:
    server = serve(answer())
    reads = client(server, "testnet").reads()
    reads.get("/fapi/v1/order", {"symbol": "BTCUSDT"})

    assert reads.trading_mode == "testnet"
    assert server.request()[0] == "GET"
    public = {name for name in dir(BinanceReads) if not name.startswith("_")}
    assert public == {"get", "trading_mode"}
    words = ("send", "place", "cancel", "submit", "post", "delete", "put")
    names = [name for name in dir(BinanceAccountReader) if not name.startswith("_")]
    assert not [name for name in names if name.startswith(words)]


@pytest.mark.parametrize(
    ("mode", "path", "host"),
    [
        ("live", "/fapi/v1/time", "fapi.binance.com"),
        ("live", "/fapi/v3/account", "fapi.binance.com"),
        ("live", "/api/v3/account", "api.binance.com"),
        ("live", "/sapi/v1/account/apiRestrictions", "api.binance.com"),
        ("testnet", "/fapi/v1/time", "demo-fapi.binance.com"),
        ("testnet", "/api/v3/account", "demo-api.binance.com"),
    ],
)
def test_each_mode_has_its_own_hosts(serve, mode, path, host) -> None:
    server = serve(answer())
    client(server, mode).send("GET", path, {})

    assert [name for name, _ in server.hosts] == [host]


def test_what_demo_does_not_serve_is_never_asked_of_live(serve) -> None:
    server = serve(answer())

    with pytest.raises(BinanceNotOffered) as raised:
        BinanceAccountReader(client(server, "testnet").reads()).key_permissions()

    assert not raised.value.may_have_arrived
    assert server.hosts == []


@pytest.mark.parametrize(
    ("status", "code"),
    [("400 Bad Request", -2013), ("401 Unauthorized", -2015), ("429 Too Many Requests", None)],
)
def test_a_refusal_keeps_its_number_and_what_it_cost(serve, status, code) -> None:
    body = f'{{"code":{code},"msg":"request ip: 10.1.2.3"}}' if code else "<html>"
    headers = ("X-MBX-USED-WEIGHT-1M: 2400", "Retry-After: 7")
    with pytest.raises(BinanceRefused) as raised:
        send(serve(answer(body, status, *headers)))

    refusal = raised.value
    assert (refusal.status, refusal.code) == (int(status[:3]), code)
    assert refusal.retry_after_secs == 7
    assert refusal.answer == RestAnswer(None, DATE_MS, 5000, 5001, 2400)
    assert not refusal.may_have_arrived
    assert "10.1.2.3" not in str(refusal)


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ('{"code":-1007,"msg":"unknown"}', "400 Bad Request"),
        ('{"code":-1006,"msg":"unknown"}', "503 Service Unavailable"),
        ('{"code":-1000,"msg":"unknown"}', "400 Bad Request"),
        ('{"code":-1001,"msg":"internal"}', "400 Bad Request"),
        ("", "408 Request Timeout"),
    ],
)
def test_an_answer_that_settles_nothing_is_a_timeout(serve, body, status) -> None:
    with pytest.raises(BinanceTimeout) as raised:
        send(serve(answer(body, status)))

    assert raised.value.may_have_arrived


@pytest.mark.parametrize(
    "script",
    [
        answer('{"code":-1008}', "503 Service Unavailable"),
        answer("", "503 Service Unavailable"),
        answer("", "302 Found", "Location: https://example.com/"),
        answer("not json"),
        answer('{"a":1,"a":2}'),
        answer('{"a":NaN}'),
        answer("[" * 100_000),
        answer('{"a":1}').replace(b"Content-Length: 7", b"Content-Length: 70"),
        b"nonsense\r\n\r\n",
        b"",
    ],
    ids=[
        "throttled",
        "503",
        "redirect",
        "text",
        "twice",
        "nan",
        "deep",
        "cut off",
        "not http",
        "closed",
    ],
)
def test_any_other_answer_is_a_failure_that_may_have_arrived(serve, script) -> None:
    server = serve(script)
    with pytest.raises(BinanceUnavailable) as raised:
        send(server)

    assert raised.value.may_have_arrived
    assert len(server.asked) == 1, "a request is never repeated"


def test_an_answer_without_end_is_cut_short(serve, monkeypatch) -> None:
    monkeypatch.setattr(binance_rest, "_MAX_ANSWER_BYTES", 1000)
    assert send(serve(answer(f'"{"x" * 998}"'))).payload == "x" * 998
    with pytest.raises(BinanceUnavailable, match="too large"):
        send(serve(answer(f'"{"x" * 999}"')))


def test_no_answer_in_the_reading_time_is_a_timeout(serve) -> None:
    server = serve(lambda server, _peer: server.wait())
    started = time.monotonic()
    with pytest.raises(BinanceTimeout) as raised:
        send(server, limits=RestLimits(2, 0.1, 5, 3000))

    assert raised.value.may_have_arrived
    assert time.monotonic() - started < 2
    assert len(server.asked) == 1, "a request is never repeated"


def test_an_answer_that_trickles_in_ends_with_the_whole_time(serve) -> None:
    def trickle(server: Server, peer: socket.socket) -> None:
        peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n")
        for _ in range(100):
            peer.sendall(b" ")
            time.sleep(0.05)

    started = time.monotonic()
    with pytest.raises(BinanceTimeout) as raised:
        send(serve(trickle), limits=RestLimits(2, 2, 0.3, 3000))

    assert raised.value.may_have_arrived
    assert time.monotonic() - started < 2


def test_a_connection_that_never_came_about_carried_nothing(serve) -> None:
    server = serve(answer())
    with socket.socket() as nobody_listens:
        nobody_listens.bind(("127.0.0.1", 0))
        server.port = nobody_listens.getsockname()[1]
        # A bound, non-listening socket can drop SYNs or actively refuse them.
        with pytest.raises((BinanceUnavailable, BinanceTimeout)) as raised:
            send(server)

    assert not raised.value.may_have_arrived
    assert server.asked == []


def test_an_explicit_connection_refusal_is_unavailable_before_delivery() -> None:
    class Refusing(http.client.HTTPConnection):
        def connect(self) -> None:
            raise ConnectionRefusedError

    transport = BinanceRestClient(
        trading_mode="testnet",
        credential=KEY,
        limits=LIMITS,
        connection=lambda host, timeout: Refusing(host, timeout=timeout),
    )
    with pytest.raises(BinanceUnavailable) as raised:
        transport.send("GET", "/fapi/v1/order", {"symbol": "BTCUSDT"})
    assert not raised.value.may_have_arrived


@pytest.mark.parametrize(("limits", "allowed"), [((3, 9, 9), 3), ((9, 9, 4), 4)])
def test_connecting_has_its_own_time(serve, limits, allowed) -> None:
    server = serve(answer())

    class Never(http.client.HTTPConnection):
        def connect(self) -> None:
            assert self.timeout == allowed
            raise TimeoutError

    server.connect = lambda host, timeout: Never(host, timeout=timeout)  # type: ignore[method-assign]
    with pytest.raises(BinanceTimeout) as raised:
        send(server, limits=RestLimits(*limits, 3000))

    assert not raised.value.may_have_arrived


def test_what_is_left_of_a_longer_time_can_only_shorten_the_wait(serve) -> None:
    server = serve(lambda server, _peer: server.wait())
    reads = client(server, limits=RestLimits(2, 5, 5, 3000)).reads()
    started = time.monotonic()
    with pytest.raises(BinanceTimeout):
        reads.get("/fapi/v1/time", {}, within_secs=0.2)
    assert time.monotonic() - started < 2
    assert server.hosts == [("fapi.binance.com", 0.2)]

    started = time.monotonic()
    with pytest.raises(BinanceTimeout):
        client(server, limits=RestLimits(2, 5, 0.2, 3000)).send(
            "GET", "/fapi/v1/time", {}, within_secs=60
        )
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("left", [0, -1])
def test_no_time_left_sends_nothing(serve, left) -> None:
    server = serve(answer())
    with pytest.raises(BinanceTimeout) as raised:
        client(server).send("POST", "/fapi/v1/order", {}, within_secs=left)

    assert not raised.value.may_have_arrived
    assert server.hosts == []


def test_a_time_that_ran_out_while_connecting_sends_nothing(serve) -> None:
    server = serve(answer())
    connect = server.connect

    def slowly(host: str, timeout: float) -> http.client.HTTPConnection:
        time.sleep(0.2)
        return connect(host, timeout)

    server.connect = slowly  # type: ignore[method-assign]
    with pytest.raises(BinanceTimeout) as raised:
        send(server, limits=RestLimits(0.1, 0.1, 0.1, 3000))

    assert not raised.value.may_have_arrived
    assert server.asked in ([], [b""])


def test_no_error_repeats_the_key_or_the_signature(serve) -> None:
    for script in (answer("", "500 X"), answer("{}", "400 X"), b""):
        with pytest.raises(BinanceRestError) as raised:
            send(serve(script))
        said = f"{raised.value} {raised.value.args} {raised.value.__cause__}"
        assert not [word for word in ("the-key", "the-secret", "signature") if word in said]


def test_a_private_key_that_cannot_sign_sends_nothing(serve) -> None:
    server = serve(answer())
    with pytest.raises(BinanceUnavailable) as raised:
        send(server, credential=KEY | {"key_type": "RSA"})

    assert not raised.value.may_have_arrived
    assert server.asked in ([], [b""])


@pytest.mark.parametrize("missing", ["", "Date: yesterday", "Date: 24 Dec 2026 10:00:00 -0000"])
def test_an_answer_without_a_usable_time_says_so(serve, missing) -> None:
    script = answer().replace(f"Date: {DATE}".encode(), (missing or "X-None: 1").encode())

    assert send(serve(script)).venue_time_ms is None


@pytest.mark.parametrize(
    "limits",
    [(0, 1, 1, 1), (1, 0, 1, 1), (1, 1, -1, 1), (1, 1, 1, 0), (1, 1, 1, 60_001)],
)
def test_limits_that_make_no_sense_are_refused(limits) -> None:
    with pytest.raises(ValueError):
        RestLimits(*limits)


@pytest.mark.parametrize(
    ("mode", "credential"),
    [
        ("sandbox", KEY),
        ("live", {"api_key": "the-key"}),
        ("live", {"api_secret": "the-secret"}),
        ("live", KEY | {"key_type": "DSA"}),
    ],
)
def test_a_client_that_could_not_work_is_not_made(mode, credential) -> None:
    with pytest.raises(ValueError):
        BinanceRestClient(trading_mode=mode, credential=credential, limits=LIMITS)


# ---- the way out ---------------------------------------------------------------------


@pytest.fixture
def no_process_proxy(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://process.invalid:1")
        monkeypatch.setenv(name.lower(), "http://process.invalid:1")


def test_without_a_venue_proxy_the_way_is_direct(no_process_proxy) -> None:
    connection = binance_rest._connect_to(None)("fapi.binance.com", 3)

    assert isinstance(connection, http.client.HTTPSConnection)
    assert (connection.host, connection.port, connection.timeout) == ("fapi.binance.com", 443, 3)
    assert connection._tunnel_host is None


def test_a_venue_proxy_is_asked_for_a_tunnel_to_binance(serve, no_process_proxy) -> None:
    server = serve(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
    proxied = BinanceRestClient(
        trading_mode="live",
        credential=KEY,
        limits=LIMITS,
        proxy=VenueProxy.parse(f"http://us%20er:p%40ss@127.0.0.1:{server.port}"),
    )
    with pytest.raises(BinanceUnavailable) as raised:
        proxied.send("GET", "/fapi/v1/order", {"symbol": "BTCUSDT"})

    assert not raised.value.may_have_arrived
    (asked,) = server.asked
    assert asked.startswith(b"CONNECT fapi.binance.com:443 HTTP/1.")
    assert b"Proxy-Authorization: Basic dXMgZXI6cEBzcw==" in asked
    assert b"the-key" not in asked


def test_a_contradictory_refusal_is_not_evidence_of_order_absence(serve) -> None:
    server = serve(answer('{"code":-2013,"status":"NEW"}', "400 Bad Request"))
    with pytest.raises(BinanceRefused) as raised:
        send(server)
    assert raised.value.code is None
    assert len(server.asked) == 1
