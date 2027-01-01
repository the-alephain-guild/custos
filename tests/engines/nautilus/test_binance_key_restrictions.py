"""The exchange's own reading of a Binance key's restrictions decides live use.

The operator's declared ``permission_scope`` is a second layer; this one asks
Binance. The judgement is closed: only reading and futures trading may be on,
the IP restriction must be on, and any other field that is on -- including one
this runner has never heard of -- refuses the key. Every test here replaces the
HTTP opener, so nothing reaches the exchange, and each one that reads asserts
the request that would have gone out, not just the answer it got back.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import http.client
import importlib.metadata
import io
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

import pytest
from structlog.testing import capture_logs

from custos.core.engine_lifecycle import VenueCredentialRestrictionsError
from custos.core.venue_proxy import VenueProxy
from custos.engines.nautilus.binance_key_restrictions import (
    API_RESTRICTIONS_PATH,
    READ_DEADLINE_SECS,
    SAPI_LIVE_BASE_URL,
    BinanceKeyRestrictionsError,
    BinanceKeyRestrictionsReader,
    KeyRestrictionsCode,
    binance_credential_restrictions_check,
    judge_key_restrictions,
    sign_query,
    verify_live_key_restrictions,
)
from custos.engines.nautilus.ledger_http import ForcedVenueProxy

API_KEY = "fake-binance-api-key-0123456789abcdef"
API_SECRET = "fake-binance-api-secret-fedcba9876543210"
CREDENTIAL = {
    "api_key": API_KEY,
    "api_secret": API_SECRET,
    "permission_scope": "trade_no_withdraw",
}
NOW_MS = 1_765_350_000_000
USER_AGENT = f"custos/{importlib.metadata.version('custos-runner')}"


def _accepted() -> dict[str, object]:
    return {
        "ipRestrict": True,
        "createTime": 1_765_000_000_000,
        "enableReading": True,
        "enableFutures": True,
        "enableWithdrawals": False,
        "enableInternalTransfer": False,
        "permitsUniversalTransfer": False,
        "enableMargin": False,
        "enableSpotAndMarginTrading": False,
        "enableVanillaOptions": False,
        "enablePortfolioMarginTrading": False,
        "enableFixApiTrade": False,
        "enableFixReadOnly": False,
    }


@dataclass
class _Response:
    body: bytes
    status: int = 200

    def read(self, limit: int = -1) -> bytes:
        return self.body if limit < 0 else self.body[:limit]

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


@dataclass
class _Opener:
    """Records every request; answers with a body, an HTTP error or a transport error."""

    body: bytes = b""
    status: int = 200
    error: BaseException | None = None
    requests: list[urllib.request.Request] = field(default_factory=list)
    timeouts: list[float] = field(default_factory=list)

    def open(self, request: urllib.request.Request, timeout: float) -> _Response:
        self.requests.append(request)
        self.timeouts.append(timeout)
        if self.error is not None:
            raise self.error
        if self.status != 200:
            raise urllib.error.HTTPError(
                request.full_url, self.status, "error", {}, io.BytesIO(self.body)
            )
        return _Response(self.body, self.status)


def _json_opener(payload: object, *, status: int = 200) -> _Opener:
    return _Opener(body=json.dumps(payload).encode("utf-8"), status=status)


def _read(opener: _Opener, credential: dict[str, object] | None = None) -> object:
    reader = BinanceKeyRestrictionsReader(
        credential or CREDENTIAL, opener=opener, clock_ms=lambda: NOW_MS
    )
    return reader.read()


def _verify(opener: _Opener, credential: dict[str, object] | None = None):
    return asyncio.run(
        verify_live_key_restrictions(
            credential or CREDENTIAL, opener=opener, clock_ms=lambda: NOW_MS
        )
    )


# --- the closed judgement ---------------------------------------------------


def test_reading_futures_and_ip_restriction_alone_are_accepted() -> None:
    judgement = judge_key_restrictions(_accepted())

    assert judgement.accepted is True
    assert judgement.violations == ()


@pytest.mark.parametrize(
    ("field_name", "code"),
    [
        ("enableWithdrawals", KeyRestrictionsCode.WITHDRAWALS_ENABLED),
        ("enableInternalTransfer", KeyRestrictionsCode.INTERNAL_TRANSFER_ENABLED),
        ("permitsUniversalTransfer", KeyRestrictionsCode.UNIVERSAL_TRANSFER_ENABLED),
        ("enableMargin", KeyRestrictionsCode.MARGIN_ENABLED),
        ("enableSpotAndMarginTrading", KeyRestrictionsCode.SPOT_AND_MARGIN_TRADING_ENABLED),
        ("enableVanillaOptions", KeyRestrictionsCode.OPTIONS_ENABLED),
        ("enablePortfolioMarginTrading", KeyRestrictionsCode.PORTFOLIO_MARGIN_ENABLED),
        ("enableFixApiTrade", KeyRestrictionsCode.FIX_TRADE_ENABLED),
        ("enableFixReadOnly", KeyRestrictionsCode.FIX_READ_ENABLED),
    ],
)
def test_every_forbidden_permission_that_is_on_refuses_the_key(field_name: str, code) -> None:
    payload = _accepted() | {field_name: True}

    judgement = judge_key_restrictions(payload)

    assert judgement.accepted is False
    assert [(v.code, v.field) for v in judgement.violations] == [(code, field_name)]


@pytest.mark.parametrize(
    ("field_name", "code"),
    [
        ("ipRestrict", KeyRestrictionsCode.IP_UNRESTRICTED),
        ("enableReading", KeyRestrictionsCode.READING_DISABLED),
        ("enableFutures", KeyRestrictionsCode.FUTURES_DISABLED),
    ],
)
def test_every_required_permission_that_is_off_refuses_the_key(field_name: str, code) -> None:
    payload = _accepted() | {field_name: False}

    judgement = judge_key_restrictions(payload)

    assert [(v.code, v.field) for v in judgement.violations] == [(code, field_name)]


def test_an_unknown_field_that_is_on_refuses_the_key() -> None:
    payload = _accepted() | {"enableSomethingNew": True}

    judgement = judge_key_restrictions(payload)

    assert [(v.code, v.field) for v in judgement.violations] == [
        (KeyRestrictionsCode.UNKNOWN_FIELD, "enableSomethingNew")
    ]


@pytest.mark.parametrize("value", [1, "true", None, [], {"on": True}])
def test_an_unknown_field_that_is_not_plainly_off_refuses_the_key(value: object) -> None:
    payload = _accepted() | {"somethingNew": value}

    judgement = judge_key_restrictions(payload)

    assert [v.code for v in judgement.violations] == [KeyRestrictionsCode.UNKNOWN_FIELD]


def test_an_unknown_field_that_is_off_does_not_refuse_the_key() -> None:
    judgement = judge_key_restrictions(_accepted() | {"enableSomethingNew": False})

    assert judgement.accepted is True


@pytest.mark.parametrize(
    "field_name",
    [
        "ipRestrict",
        "enableReading",
        "enableFutures",
        "enableWithdrawals",
        "enableInternalTransfer",
        "permitsUniversalTransfer",
        "enableMargin",
        "enableSpotAndMarginTrading",
        "enableVanillaOptions",
        "enablePortfolioMarginTrading",
        "enableFixApiTrade",
        "enableFixReadOnly",
    ],
)
def test_a_missing_permission_field_refuses_the_key(field_name: str) -> None:
    payload = _accepted()
    del payload[field_name]

    judgement = judge_key_restrictions(payload)

    assert [(v.code, v.field) for v in judgement.violations] == [
        (KeyRestrictionsCode.FIELD_MISSING, field_name)
    ]


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("enableWithdrawals", 0),
        ("enableWithdrawals", "false"),
        ("enableWithdrawals", None),
        ("ipRestrict", 1),
        ("ipRestrict", "true"),
        ("enableFutures", "true"),
        ("createTime", True),
        ("createTime", "1765000000000"),
        ("createTime", -1),
        ("tradingAuthorityExpirationTime", "soon"),
    ],
)
def test_a_field_of_the_wrong_type_refuses_the_key(field_name: str, value: object) -> None:
    payload = _accepted() | {field_name: value}

    judgement = judge_key_restrictions(payload)

    assert [(v.code, v.field) for v in judgement.violations] == [
        (KeyRestrictionsCode.FIELD_INVALID, field_name)
    ]


@pytest.mark.parametrize("payload", [[], "ok", None, 1, True])
def test_a_reading_that_is_not_an_object_refuses_the_key(payload: object) -> None:
    judgement = judge_key_restrictions(payload)

    assert [v.code for v in judgement.violations] == [KeyRestrictionsCode.RESPONSE_INVALID]


def test_every_violation_is_listed_and_withdrawals_lead() -> None:
    payload = _accepted() | {
        "ipRestrict": False,
        "enableWithdrawals": True,
        "permitsUniversalTransfer": True,
    }

    judgement = judge_key_restrictions(payload)

    assert [v.code for v in judgement.violations] == [
        KeyRestrictionsCode.WITHDRAWALS_ENABLED,
        KeyRestrictionsCode.UNIVERSAL_TRANSFER_ENABLED,
        KeyRestrictionsCode.IP_UNRESTRICTED,
    ]


# --- the request that goes out ----------------------------------------------


def test_the_reading_is_one_signed_get_to_the_live_sapi_host() -> None:
    opener = _json_opener(_accepted())

    assert _read(opener) == _accepted()

    (request,) = opener.requests
    url = urllib.parse.urlsplit(request.full_url)
    assert f"{url.scheme}://{url.netloc}" == SAPI_LIVE_BASE_URL == "https://api.binance.com"
    assert url.path == API_RESTRICTIONS_PATH == "/sapi/v1/account/apiRestrictions"
    assert request.get_method() == "GET"
    assert request.data is None
    assert request.get_header("X-mbx-apikey") == API_KEY
    assert request.get_header("User-agent") == USER_AGENT
    unsigned, _, signature_part = url.query.rpartition("&")
    assert urllib.parse.parse_qsl(unsigned, strict_parsing=True) == [
        ("recvWindow", "5000"),
        ("timestamp", str(NOW_MS)),
    ]
    name, _, signature = signature_part.partition("=")
    assert name == "signature"
    expected = hmac.new(
        API_SECRET.encode("utf-8"), unsigned.encode("ascii"), hashlib.sha256
    ).hexdigest()
    assert signature == expected
    assert API_SECRET not in request.full_url
    assert opener.timeouts == [10]


def test_the_signature_matches_binance_s_published_hmac_example() -> None:
    # The worked HMAC SHA256 example of Binance's "Signed endpoint" documentation:
    # its documentation secret, query string and resulting signature.
    secret = "NhqPtmdSJYdKjVHjA7PZj4Mge3R5YNiP1e3UZjInClVN65XAbvqqM6A7H5fATj0j"
    query = (
        "symbol=LTCBTC&side=BUY&type=LIMIT&timeInForce=GTC&quantity=1&price=0.1"
        "&recvWindow=5000&timestamp=1499827319559"
    )

    assert sign_query(secret, query) == (
        "c8db56825ae71d6d79447849e617115f4a920fa2acdcab2b053c4b2838bd6b71"
    )


def test_the_reading_signs_its_own_query_with_the_published_function() -> None:
    opener = _json_opener(_accepted())

    _read(opener)

    (request,) = opener.requests
    unsigned, _, signature_part = urllib.parse.urlsplit(request.full_url).query.rpartition("&")
    assert signature_part == f"signature={sign_query(API_SECRET, unsigned)}"


class _LoopbackProxy:
    """A loopback listener that records what a client sends it and refuses the tunnel."""

    def __init__(self) -> None:
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.port = self.server.getsockname()[1]
        self.received = b""
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        connection, _ = self.server.accept()
        connection.settimeout(3)
        try:
            while b"\r\n\r\n" not in self.received:
                chunk = connection.recv(4096)
                if not chunk:
                    break
                self.received += chunk
            connection.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        finally:
            connection.close()
            self.server.close()


@pytest.fixture
def loopback_only(monkeypatch) -> list[str]:
    """Refuse every connection that does not go to the loopback address."""

    attempted: list[str] = []
    real = socket.create_connection

    def create_connection(address, *args, **kwargs):
        attempted.append(str(address[0]))
        if address[0] != "127.0.0.1":
            raise OSError("test refused a non-loopback connection")
        return real(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", create_connection)
    return attempted


@pytest.mark.parametrize("bypass", ["*", ".binance.com", "api.binance.com"])
def test_the_reading_goes_through_the_operator_proxy_whatever_no_proxy_says(
    monkeypatch, loopback_only: list[str], bypass: str
) -> None:
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.setenv(name, bypass)
    monkeypatch.setenv("HTTPS_PROXY", "http://elsewhere.example:3128")
    listener = _LoopbackProxy()
    proxy = VenueProxy.parse(f"http://alice:proxy-pass@127.0.0.1:{listener.port}")

    with pytest.raises(BinanceKeyRestrictionsError) as caught:
        BinanceKeyRestrictionsReader(CREDENTIAL, proxy=proxy, clock_ms=lambda: NOW_MS).read()
    listener.thread.join(3)

    assert loopback_only == ["127.0.0.1"]
    request_line, _, headers = listener.received.decode("latin-1").partition("\r\n")
    assert request_line == "CONNECT api.binance.com:443 HTTP/1.1"
    assert "Proxy-Authorization: Basic YWxpY2U6cHJveHktcGFzcw==" in headers
    assert API_KEY not in listener.received.decode("latin-1")
    assert caught.value.code is KeyRestrictionsCode.UNREACHABLE


def test_without_an_operator_proxy_the_process_proxy_is_ignored(
    monkeypatch, loopback_only: list[str]
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")

    with pytest.raises(BinanceKeyRestrictionsError):
        BinanceKeyRestrictionsReader(CREDENTIAL, clock_ms=lambda: NOW_MS).read()

    assert loopback_only == ["api.binance.com"]


def test_the_forced_proxy_keeps_the_venue_host_and_tunnels_to_it() -> None:
    forced = ForcedVenueProxy(VenueProxy.parse("http://proxy.example"))
    request = urllib.request.Request(f"{SAPI_LIVE_BASE_URL}{API_RESTRICTIONS_PATH}")

    opener = urllib.request.build_opener()
    (https,) = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler)]
    request = https.https_request(request)
    request = forced.https_request(request)

    assert forced.handler_order > urllib.request.HTTPSHandler.handler_order
    assert request.host == "proxy.example:80"
    assert request._tunnel_host == "api.binance.com"
    assert request.unredirected_hdrs["Host"] == "api.binance.com"
    assert "Proxy-authorization" not in request.unredirected_hdrs


@pytest.mark.parametrize("key_type", ["ED25519", "RSA", "rsa"])
def test_a_non_hmac_key_is_refused_before_anything_is_sent(key_type: str) -> None:
    opener = _json_opener(_accepted())

    with pytest.raises(BinanceKeyRestrictionsError) as caught:
        _read(opener, CREDENTIAL | {"key_type": key_type})

    assert caught.value.code is KeyRestrictionsCode.KEY_TYPE_UNSUPPORTED
    assert caught.value.violation is True
    assert opener.requests == []


@pytest.mark.parametrize("missing", ["api_key", "api_secret"])
def test_an_incomplete_credential_is_refused_before_anything_is_sent(missing: str) -> None:
    opener = _json_opener(_accepted())
    credential = dict(CREDENTIAL)
    credential[missing] = ""

    with pytest.raises(BinanceKeyRestrictionsError) as caught:
        _read(opener, credential)

    assert caught.value.code is KeyRestrictionsCode.CREDENTIAL_INCOMPLETE
    assert opener.requests == []


# --- what the exchange can answer instead ------------------------------------


@pytest.mark.parametrize(
    ("status", "body", "code", "violation"),
    [
        (
            401,
            {"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."},
            KeyRestrictionsCode.KEY_REJECTED,
            True,
        ),
        (
            400,
            {"code": -2014, "msg": "API-key format invalid."},
            KeyRestrictionsCode.KEY_REJECTED,
            True,
        ),
        (
            400,
            {"code": -1022, "msg": "Signature for this request is not valid."},
            KeyRestrictionsCode.SIGNATURE_REJECTED,
            True,
        ),
        (
            400,
            {"code": -1021, "msg": "Timestamp for this request is outside of the recvWindow."},
            KeyRestrictionsCode.CLOCK_SKEW,
            False,
        ),
        (
            429,
            {"code": -1003, "msg": "Too many requests."},
            KeyRestrictionsCode.RATE_LIMITED,
            False,
        ),
        (
            418,
            {"code": -1003, "msg": "Way too many requests; IP banned."},
            KeyRestrictionsCode.IP_BANNED,
            False,
        ),
        (
            500,
            {"code": -1000, "msg": "An unknown error occurred."},
            KeyRestrictionsCode.HTTP_ERROR,
            False,
        ),
        (503, "Service Unavailable", KeyRestrictionsCode.HTTP_ERROR, False),
        (503, {"code": -2015}, KeyRestrictionsCode.HTTP_ERROR, False),
        (408, {"code": -1022}, KeyRestrictionsCode.HTTP_ERROR, False),
        (403, None, KeyRestrictionsCode.HTTP_ERROR, False),
    ],
)
def test_a_non_200_answer_is_refused_with_a_readable_reason(
    status: int, body: object, code, violation: bool
) -> None:
    raw = b"" if body is None else json.dumps(body).encode()
    opener = _Opener(body=raw, status=status)

    with pytest.raises(BinanceKeyRestrictionsError) as caught:
        _read(opener)

    assert caught.value.code is code
    assert caught.value.violation is violation
    assert caught.value.http_status == status
    assert isinstance(caught.value, VenueCredentialRestrictionsError)
    assert caught.value.reason_code == code.value
    assert caught.value.__cause__ is None
    assert len(opener.requests) == 1


def test_a_transport_failure_is_a_read_failure_not_a_violation() -> None:
    opener = _Opener(error=urllib.error.URLError("connection refused"))

    with pytest.raises(BinanceKeyRestrictionsError) as caught:
        _read(opener)

    assert caught.value.code is KeyRestrictionsCode.UNREACHABLE
    assert caught.value.violation is False


def test_a_timeout_is_a_read_failure_not_a_violation() -> None:
    opener = _Opener(error=TimeoutError("timed out"))

    with pytest.raises(BinanceKeyRestrictionsError) as caught:
        _read(opener)

    assert caught.value.code is KeyRestrictionsCode.UNREACHABLE


@pytest.mark.parametrize(
    "error",
    [
        http.client.IncompleteRead(b"partial"),
        http.client.LineTooLong("header line"),
        http.client.RemoteDisconnected("closed"),
    ],
)
def test_a_broken_http_exchange_is_a_read_failure_named_by_its_type(error) -> None:
    with capture_logs() as events, pytest.raises(BinanceKeyRestrictionsError) as caught:
        _verify(_Opener(error=error))

    assert caught.value.code is KeyRestrictionsCode.UNREACHABLE
    assert caught.value.violation is False
    assert caught.value.error_type == type(error).__name__
    (logged,) = [e for e in events if e["event"] == "binance_key_restrictions_refused"]
    assert logged["error_type"] == type(error).__name__


def test_a_transport_failure_is_logged_with_its_type_only() -> None:
    with capture_logs() as events, pytest.raises(BinanceKeyRestrictionsError):
        _verify(_Opener(error=urllib.error.URLError(f"refused for {API_KEY}")))

    (logged,) = [e for e in events if e["event"] == "binance_key_restrictions_refused"]
    assert logged["error_type"] == "URLError"
    assert API_KEY not in json.dumps(events, default=str)


@dataclass
class _HangingOpener(_Opener):
    release: threading.Event = field(default_factory=threading.Event)

    def open(self, request: urllib.request.Request, timeout: float) -> _Response:
        self.requests.append(request)
        self.release.wait(5)
        return _Response(json.dumps(_accepted()).encode())


def test_a_reading_that_outlives_its_deadline_is_a_read_failure() -> None:
    opener = _HangingOpener()

    async def scenario() -> tuple[BinanceKeyRestrictionsError, float]:
        started = time.monotonic()
        try:
            await verify_live_key_restrictions(
                CREDENTIAL, opener=opener, clock_ms=lambda: NOW_MS, deadline_secs=0.2
            )
        except BinanceKeyRestrictionsError as error:
            return error, time.monotonic() - started
        finally:
            # The abandoned thread is released so the test loop can close.
            opener.release.set()
        raise AssertionError("the reading should have outlived its deadline")

    error, elapsed = asyncio.run(scenario())

    assert elapsed < 2
    assert error.code is KeyRestrictionsCode.READ_DEADLINE_EXCEEDED
    assert error.violation is False


def test_the_default_deadline_bounds_the_whole_reading() -> None:
    assert 10 < READ_DEADLINE_SECS <= 60


def _padded_json(size: int) -> bytes:
    body = json.dumps(_accepted()).encode()
    return body[:-1] + b" " * (size - len(body)) + b"}"


def test_a_valid_answer_just_under_the_bound_is_read() -> None:
    assert _read(_Opener(body=_padded_json(64 * 1024))) == _accepted()


@pytest.mark.parametrize(
    "body",
    [b"not json", b"", b'{"ipRestrict": NaN}', _padded_json(64 * 1024 + 1)],
)
def test_an_unreadable_200_body_is_a_read_failure(body: bytes) -> None:
    with pytest.raises(BinanceKeyRestrictionsError) as caught:
        _read(_Opener(body=body))

    assert caught.value.code is KeyRestrictionsCode.RESPONSE_UNREADABLE
    assert caught.value.violation is False


def test_a_duplicated_field_cannot_hide_an_enabled_permission() -> None:
    body = b'{"enableWithdrawals": true, "enableWithdrawals": false}'

    with pytest.raises(BinanceKeyRestrictionsError) as caught:
        _read(_Opener(body=body))

    assert caught.value.code is KeyRestrictionsCode.FIELD_INVALID
    assert caught.value.violation is True


@pytest.mark.parametrize(
    "payload",
    [
        {"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."},
        {},
        [],
        "ok",
        None,
    ],
)
def test_a_200_answer_with_none_of_the_known_fields_is_a_failed_reading(payload) -> None:
    # Not an answer about this key at all, so it settles nothing about it.
    with pytest.raises(BinanceKeyRestrictionsError) as caught:
        _verify(_json_opener(payload))

    assert caught.value.code is KeyRestrictionsCode.RESPONSE_UNRECOGNISED
    assert caught.value.violation is False


def test_an_answer_with_some_known_fields_is_still_judged_closed() -> None:
    payload = {"ipRestrict": True, "enableReading": True}

    with pytest.raises(BinanceKeyRestrictionsError) as caught:
        _verify(_json_opener(payload))

    assert caught.value.code is KeyRestrictionsCode.FIELD_MISSING
    assert caught.value.violation is True


def test_a_float_timestamp_field_is_not_accepted_as_an_integer() -> None:
    payload = json.dumps(_accepted()).replace("1765000000000", "1765000000000.0")

    with pytest.raises(BinanceKeyRestrictionsError) as caught:
        asyncio.run(
            verify_live_key_restrictions(
                CREDENTIAL, opener=_Opener(body=payload.encode()), clock_ms=lambda: NOW_MS
            )
        )

    assert caught.value.code is KeyRestrictionsCode.FIELD_INVALID


# --- the start-time check ----------------------------------------------------


def test_a_verified_reading_is_marked_verified() -> None:
    outcome = _verify(_json_opener(_accepted()))

    assert outcome.status == "verified"


def test_a_refused_reading_raises_the_leading_violation() -> None:
    opener = _json_opener(_accepted() | {"enableWithdrawals": True, "ipRestrict": False})

    with pytest.raises(BinanceKeyRestrictionsError) as caught:
        _verify(opener)

    assert caught.value.code is KeyRestrictionsCode.WITHDRAWALS_ENABLED
    assert caught.value.violation is True
    assert caught.value.fields == ("enableWithdrawals", "ipRestrict")


def test_testnet_is_marked_not_read_and_never_calls_sapi() -> None:
    opener = _json_opener(_accepted())
    check = binance_credential_restrictions_check(opener=opener, clock_ms=lambda: NOW_MS)

    outcome = asyncio.run(check("binance_perpetual", "testnet", CREDENTIAL))

    assert outcome.status == "not_read"
    assert outcome.reason_code == "binance_demo_has_no_sapi"
    assert opener.requests == []


@pytest.mark.parametrize("mode", ["live", "testnet"])
def test_binance_spot_is_not_judged_and_says_so(mode: str) -> None:
    opener = _json_opener(_accepted())
    check = binance_credential_restrictions_check(opener=opener, clock_ms=lambda: NOW_MS)

    outcome = asyncio.run(check("binance", mode, CREDENTIAL))

    assert outcome.status == "not_read"
    assert outcome.reason_code == "binance_spot_key_restrictions_unjudged"
    assert opener.requests == []


@pytest.mark.parametrize(
    "connector", ["okx", "okx_perpetual", "sodex", "sodex_perpetual", "papertrade"]
)
def test_venues_without_an_implemented_reading_say_so(connector: str) -> None:
    opener = _json_opener(_accepted())
    check = binance_credential_restrictions_check(opener=opener, clock_ms=lambda: NOW_MS)

    outcome = asyncio.run(check(connector, "live", CREDENTIAL))

    assert outcome.status == "not_applicable"
    assert outcome.reason_code == "venue_restrictions_reading_not_implemented"
    assert opener.requests == []


def test_live_binance_perpetual_is_read_through_the_check() -> None:
    opener = _json_opener(_accepted())
    check = binance_credential_restrictions_check(opener=opener, clock_ms=lambda: NOW_MS)

    outcome = asyncio.run(check("binance_perpetual", "live", CREDENTIAL))

    assert outcome.status == "verified"
    assert len(opener.requests) == 1


# --- red line: the key never reaches a log, an error or a reason ------------


def _signature_of(opener: _Opener) -> str:
    (request,) = opener.requests
    return urllib.parse.urlsplit(request.full_url).query.rpartition("signature=")[2]


@pytest.mark.parametrize(
    "opener",
    [
        _json_opener(_accepted()),
        _json_opener(_accepted() | {"enableWithdrawals": True, "surprise": True}),
        _Opener(
            body=json.dumps(
                {"code": -2015, "msg": f"Invalid API-key {API_KEY}, request ip: 203.0.113.9"}
            ).encode(),
            status=401,
        ),
        _Opener(body=b"<html>" + API_KEY.encode() + b"</html>", status=502),
        _Opener(error=urllib.error.URLError(f"refused {API_KEY}")),
    ],
)
def test_no_log_line_or_error_carries_the_key_the_secret_or_the_signature(
    opener: _Opener,
) -> None:
    with capture_logs() as events:
        try:
            outcome = _verify(opener)
        except BinanceKeyRestrictionsError as error:
            rendered_error = f"{error!s} {error!r} {error.reason_code}"
        else:
            rendered_error = repr(outcome)

    assert events, "the outcome must be logged"
    rendered = json.dumps(events, default=str) + rendered_error
    for secret in (API_KEY, API_SECRET, _signature_of(opener), "203.0.113.9"):
        assert secret not in rendered
