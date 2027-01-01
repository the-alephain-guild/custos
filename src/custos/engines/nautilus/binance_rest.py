"""One request to Binance's REST API, and exactly what came of it.

The account reader and whatever places or cancels an order outside the engine share this
client. It never repeats a request: whether to ask again is the caller's decision, and for
an order it is a decision about money. A caller tells three outcomes apart by type:

- ``BinanceRefused``: Binance answered, and the answer is no;
- ``BinanceTimeout``: no answer came in the time the caller allowed;
- ``BinanceUnavailable``: the request or its answer failed in another way.

``may_have_arrived`` says whether Binance may have acted on the request all the same.

The venue proxy is the operator's or none, never the process's own. No error message
carries the key, the signature, the address asked or Binance's own text, which can repeat
the caller's IP address.
"""

from __future__ import annotations

import base64
import http.client
import json
import ssl
import time
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from email.utils import parsedate_to_datetime
from typing import Any

from custos.core.venue_proxy import VenueProxy
from custos.engines.nautilus.binance_ledger import (
    _FUTURES_DEMO,
    _FUTURES_LIVE,
    _SPOT_DEMO,
    _SPOT_LIVE,
    BinanceVenueLedgerError,
    sign_request,
)
from custos.engines.nautilus.ledger_http import (
    USER_AGENT,
    VenueLedgerError,
    _reject_constant,
    _unique_object,
)

_MAX_ANSWER_BYTES = 16 * 1024 * 1024
_CHUNK_BYTES = 64 * 1024
_KEY_TYPES = frozenset({"HMAC", "RSA", "ED25519"})
# All that may be sent besides a GET. A key can do more than place an order; this cannot.
_WRITES = frozenset(
    {
        ("POST", "/fapi/v1/order"),
        ("DELETE", "/fapi/v1/order"),
        ("POST", "/fapi/v1/countdownCancelAll"),
    }
)
_HOSTS = {
    ("live", "fapi"): _FUTURES_LIVE,
    ("testnet", "fapi"): _FUTURES_DEMO,
    ("live", "api"): _SPOT_LIVE,
    ("testnet", "api"): _SPOT_DEMO,
    ("live", "sapi"): _SPOT_LIVE,
}
_WEIGHT_HEADERS = ("X-MBX-USED-WEIGHT-1M", "X-SAPI-USED-IP-WEIGHT-1M")
# Answered, not settled, whatever the HTTP status. Binance says "execution status unknown" of
# -1006 and -1007. Of -1000 and -1001 it says only that an error occurred while it was
# processing the request, which leaves open how far it had got.
_UNSETTLED_CODES = frozenset({-1000, -1001, -1006, -1007})


@dataclass(frozen=True, slots=True)
class RestAnswer:
    payload: Any
    # When Binance's edge wrote the answer, to the second.
    venue_time_ms: int | None
    sent_at_ms: int
    read_at_ms: int
    # The request weight this address had used this minute, as the answer says.
    used_weight: int | None


class BinanceRestError(RuntimeError):
    may_have_arrived = True


class BinanceRefused(BinanceRestError):
    """Binance's own no. ``code`` is its error number, when the answer carried one."""

    may_have_arrived = False

    def __init__(
        self,
        status: int,
        code: int | None,
        answer: RestAnswer,
        retry_after_secs: int | None = None,
    ) -> None:
        super().__init__(f"Binance refused the request: HTTP {status}, code {code}")
        # Its times and used weight; the payload is left out.
        self.answer = answer
        self.status = status
        self.code = code
        self.retry_after_secs = retry_after_secs


class BinanceTimeout(BinanceRestError):
    def __init__(self, message: str, *, may_have_arrived: bool) -> None:
        super().__init__(message)
        self.may_have_arrived = may_have_arrived


class BinanceUnavailable(BinanceRestError):
    def __init__(self, message: str, *, may_have_arrived: bool = True) -> None:
        super().__init__(message)
        self.may_have_arrived = may_have_arrived


class BinanceNotOffered(BinanceRestError):
    """This cannot be read here, on Demo as a rule. It says nothing about the account."""

    may_have_arrived = False


@dataclass(frozen=True, slots=True)
class RestLimits:
    """How long the caller waits. ``total_secs`` covers a request from start to decoded answer.

    The system's name lookup is not interrupted; its time counts, and ends the request late.
    """

    connect_secs: float
    read_secs: float
    total_secs: float
    receive_window_ms: int

    def __post_init__(self) -> None:
        if min(self.connect_secs, self.read_secs, self.total_secs) <= 0:
            raise ValueError("every time limit must be positive")
        if not 0 < self.receive_window_ms <= 60_000:
            raise ValueError("the receive window is between 1 and 60000 ms")


def _connect_to(proxy: VenueProxy | None) -> Callable[[str, float], http.client.HTTPConnection]:
    context = ssl.create_default_context()

    def connection(host: str, timeout: float) -> http.client.HTTPConnection:
        if proxy is None:
            return http.client.HTTPSConnection(host, timeout=timeout, context=context)
        parts = urllib.parse.urlsplit(proxy.url)
        tunnel = http.client.HTTPSConnection(
            parts.hostname or "", parts.port or 80, timeout=timeout, context=context
        )
        headers = {}
        if parts.username is not None:
            user = urllib.parse.unquote(parts.username)
            password = urllib.parse.unquote(parts.password or "")
            token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
            headers["Proxy-Authorization"] = f"Basic {token}"
        tunnel.set_tunnel(host, 443, headers=headers)
        return tunnel

    return connection


class BinanceRestClient:
    """Requests signed with one key, to Demo or to live, never from one to the other.

    It can place and cancel an ordinary futures order and set the countdown that cancels
    them, and no more. Hand ``reads()`` to code that has only to look.
    """

    def __init__(
        self,
        *,
        trading_mode: str,
        credential: Mapping[str, Any],
        limits: RestLimits,
        proxy: VenueProxy | None = None,
        connection: Callable[[str, float], http.client.HTTPConnection] | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        if trading_mode not in {"testnet", "live"}:
            raise ValueError("Binance is reached in testnet or live mode only")
        key, secret = credential.get("api_key"), credential.get("api_secret")
        key_type = str(credential.get("key_type") or "HMAC").upper()
        if not (isinstance(key, str) and key and isinstance(secret, str) and secret):
            raise ValueError("the credential has no key and secret")
        if key_type not in _KEY_TYPES:
            raise ValueError("the credential has an unsupported key type")
        self.trading_mode = trading_mode
        self._key, self._secret, self._key_type = key, secret, key_type
        self._limits = limits
        self._connection = connection or _connect_to(proxy)
        self._clock_ms = clock_ms or (lambda: time.time_ns() // 1_000_000)

    def reads(self) -> BinanceReads:
        return BinanceReads(self)

    def send(
        self,
        method: str,
        path: str,
        parameters: Mapping[str, Any],
        *,
        signed: bool = True,
        within_secs: float | None = None,
    ) -> RestAnswer:
        """Send one request, once. Blocking; call it off the event loop.

        ``within_secs`` is what is left of a time the caller has for several requests; it
        can only shorten the client's own limits.
        """

        if method != "GET" and (method, path) not in _WRITES:
            raise ValueError(f"this client does not send {method} {path}")
        total_secs = self._limits.total_secs
        if within_secs is not None:
            total_secs = min(total_secs, within_secs)
        if total_secs <= 0:
            raise BinanceTimeout("no time is left for the request", may_have_arrived=False)
        base = _HOSTS.get((self.trading_mode, path.split("/")[1]))
        if base is None:
            raise BinanceNotOffered(f"{self.trading_mode} has no {path}")
        ends = time.monotonic() + total_secs
        sent_at_ms = self._clock_ms()
        connection = self._connection(
            urllib.parse.urlsplit(base).netloc,
            min(self._limits.connect_secs, total_secs),
        )
        arrived = False
        try:
            try:
                connection.connect()
                self._wait(connection, ends)
                arrived = True
                connection.request(
                    method,
                    self._target(path, parameters, sent_at_ms if signed else None),
                    headers={
                        "Accept": "application/json",
                        "User-Agent": USER_AGENT,
                        **({"X-MBX-APIKEY": self._key} if signed else {}),
                    },
                )
                response = connection.getresponse()
                body = self._body(connection, response, ends)
            except TimeoutError:
                raise BinanceTimeout(
                    "Binance did not answer in time", may_have_arrived=arrived
                ) from None
            except (OSError, http.client.HTTPException) as error:
                raise BinanceUnavailable(
                    f"Binance could not be reached: {type(error).__name__}",
                    may_have_arrived=arrived,
                ) from None
        finally:
            connection.close()
        headers = response.headers
        weights = [_count(headers.get(name)) for name in _WEIGHT_HEADERS]
        answer = RestAnswer(
            payload=None,
            venue_time_ms=_date_ms(headers.get("Date")),
            sent_at_ms=sent_at_ms,
            read_at_ms=self._clock_ms(),
            used_weight=next((weight for weight in weights if weight is not None), None),
        )
        payload, readable = _decode(body)
        code = payload.get("code") if isinstance(payload, dict) else None
        code = code if type(code) is int else None
        if code in _UNSETTLED_CODES or response.status == 408:
            raise BinanceTimeout("Binance does not know what came of it", may_have_arrived=True)
        if 400 <= response.status < 500:
            raise BinanceRefused(response.status, code, answer, _count(headers.get("Retry-After")))
        if response.status != 200:
            raise BinanceUnavailable(f"Binance answered HTTP {response.status}")
        if not readable:
            raise BinanceUnavailable("Binance's answer is not JSON")
        return replace(answer, payload=payload)

    def _target(self, path: str, parameters: Mapping[str, Any], timestamp_ms: int | None) -> str:
        sent = dict(parameters)
        if timestamp_ms is None:
            query = urllib.parse.urlencode(sent)
            return f"{path}?{query}" if query else path
        sent["recvWindow"] = self._limits.receive_window_ms
        sent["timestamp"] = timestamp_ms
        query = urllib.parse.urlencode(sent)
        try:
            signature = sign_request(self._key_type, self._secret, query.encode("ascii"))
        except BinanceVenueLedgerError:
            raise BinanceUnavailable(
                "the private key cannot sign", may_have_arrived=False
            ) from None
        return f"{path}?{query}&signature={urllib.parse.quote(signature, safe='')}"

    def _wait(self, connection: http.client.HTTPConnection, ends: float) -> None:
        left = ends - time.monotonic()
        if left <= 0:
            raise TimeoutError
        if connection.sock is not None:
            connection.sock.settimeout(min(self._limits.read_secs, left))

    def _body(
        self,
        connection: http.client.HTTPConnection,
        response: http.client.HTTPResponse,
        ends: float,
    ) -> bytes:
        body = b""
        while True:
            self._wait(connection, ends)
            chunk = response.read1(_CHUNK_BYTES)
            if not chunk:
                break
            body += chunk
            if len(body) > _MAX_ANSWER_BYTES:
                raise BinanceUnavailable("Binance's answer is too large")
        if response.length:
            raise BinanceUnavailable("Binance's answer broke off")
        return body


class BinanceReads:
    """The reading half of a client: there is no way to place or cancel an order here."""

    __slots__ = ("_client",)

    def __init__(self, client: BinanceRestClient) -> None:
        self._client = client

    @property
    def trading_mode(self) -> str:
        return self._client.trading_mode

    def get(
        self,
        path: str,
        parameters: Mapping[str, Any],
        *,
        signed: bool = True,
        within_secs: float | None = None,
    ) -> RestAnswer:
        return self._client.send("GET", path, parameters, signed=signed, within_secs=within_secs)


def _decode(body: bytes) -> tuple[Any, bool]:
    try:
        return json.loads(
            body, object_pairs_hook=_unique_object, parse_constant=_reject_constant
        ), True
    except (ValueError, RecursionError, VenueLedgerError):
        return None, False


def _count(value: str | None) -> int | None:
    return int(value) if value and value.isascii() and value.isdecimal() else None


def _date_ms(value: str | None) -> int | None:
    try:
        written = parsedate_to_datetime(value or "")
    except (TypeError, ValueError):
        return None
    return int(written.timestamp()) * 1000 if written.tzinfo is not None else None


__all__ = [
    "BinanceNotOffered",
    "BinanceReads",
    "BinanceRefused",
    "BinanceRestClient",
    "BinanceRestError",
    "BinanceTimeout",
    "BinanceUnavailable",
    "RestAnswer",
    "RestLimits",
]
