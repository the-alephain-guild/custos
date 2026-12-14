"""Bounded read-only venue transport and exact ledger values."""

from __future__ import annotations

import base64
import hashlib
import importlib.metadata
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from custos.core.venue_proxy import VenueProxy


class VenueLedgerError(RuntimeError):
    pass


MAX_VENUE_RESPONSE_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class ExactVenueResponse:
    data: Any
    payload_digest: str


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise VenueLedgerError("venue response contains duplicate JSON keys")
        result[key] = value
    return result


def _reject_constant(_value):
    raise VenueLedgerError("venue response contains a nonfinite JSON constant")


def _successful_data(document):
    if not isinstance(document, dict) or str(document.get("code")) != "0" or "data" not in document:
        raise VenueLedgerError("venue ledger response is not successful")
    return document["data"]


def decode_exact_venue_response(payload: bytes) -> ExactVenueResponse:
    try:
        if not isinstance(payload, bytes) or len(payload) > MAX_VENUE_RESPONSE_BYTES:
            raise VenueLedgerError("venue response exceeds the bounded JSON size")
        document = json.loads(
            payload,
            parse_float=Decimal,
            parse_constant=_reject_constant,
            object_pairs_hook=_unique_object,
        )
        return ExactVenueResponse(_successful_data(document), hashlib.sha256(payload).hexdigest())
    except (TypeError, ValueError, UnicodeError, RecursionError) as error:
        raise VenueLedgerError("venue response JSON is invalid") from error


def _user_agent() -> str:
    # Venue gateways refuse urllib's default ``Python-urllib/<version>``: the
    # SoDEX gateway answers it with 403 even on its public endpoints.
    try:
        return f"custos/{importlib.metadata.version('custos-runner')}"
    except importlib.metadata.PackageNotFoundError:
        return "custos"


USER_AGENT = _user_agent()


class NoVenueRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise VenueLedgerError("venue ledger redirects are forbidden")


class ForcedVenueProxy(urllib.request.BaseHandler):
    """Send every request through the operator's venue proxy, without exception.

    urllib's own ProxyHandler consults ``NO_PROXY`` and would send a read direct
    while the engine's clients keep using the proxy, so one key would be seen
    from two egress addresses. This handler sets the proxy on each request
    itself, after urllib has fixed the venue's Host header; an empty
    ProxyHandler next to it keeps the process environment out.
    """

    # Request preprocessors run in handler order; the HTTP handlers (500) set the
    # Host header from the venue's address first.
    handler_order = 900

    def __init__(self, proxy: VenueProxy) -> None:
        parts = urllib.parse.urlsplit(proxy.url)
        host = parts.hostname or ""
        port = parts.port or 80
        self.proxy = proxy
        self._hostport = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        self._authorization: str | None = None
        if parts.username is not None:
            user = urllib.parse.unquote(parts.username)
            password = urllib.parse.unquote(parts.password or "")
            token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
            self._authorization = f"Basic {token}"

    def http_request(self, request: urllib.request.Request) -> urllib.request.Request:
        if not request.has_header("Host"):
            request.add_unredirected_header("Host", request.host)
        if self._authorization is not None:
            # For an https target urllib moves this header onto the CONNECT request.
            request.add_unredirected_header("Proxy-authorization", self._authorization)
        request.set_proxy(self._hostport, "http")
        return request

    https_request = http_request


def venue_opener(proxy: VenueProxy | None) -> urllib.request.OpenerDirector:
    """A read-only venue opener: the operator's proxy or a direct connection.

    Never the process environment's proxies, and never a redirect.
    """
    handlers: list[urllib.request.BaseHandler] = [
        urllib.request.ProxyHandler({}),
        NoVenueRedirect(),
    ]
    if proxy is not None:
        handlers.append(ForcedVenueProxy(proxy))
    return urllib.request.build_opener(*handlers)


class ReadOnlyVenueHttp:
    def __init__(
        self,
        base_url: str,
        minimum_interval: float = 0.45,
        *,
        before_request: Callable[[], None] | None = None,
        direct: bool = False,
    ) -> None:
        self.base_url = base_url
        self._last_request = 0.0
        self._minimum_interval = minimum_interval
        handlers: list[urllib.request.BaseHandler] = [NoVenueRedirect()]
        if direct:
            handlers.append(urllib.request.ProxyHandler({}))
        self._opener = urllib.request.build_opener(*handlers)
        self.before_request = before_request

    def get(
        self, path: str, params: dict[str, object], headers: dict[str, str] | None = None
    ) -> Any:
        try:
            payload = self._request(path, params, headers)
            return _successful_data(json.loads(payload, parse_float=Decimal))
        except (TypeError, ValueError, UnicodeError) as error:
            raise VenueLedgerError("venue ledger request failed") from error

    def get_exact(
        self, path: str, params: dict[str, object], headers: dict[str, str] | None = None
    ) -> ExactVenueResponse:
        return decode_exact_venue_response(self._request(path, params, headers))

    def _request(self, path, params, headers) -> bytes:
        query = urllib.parse.urlencode(params)
        target = path + ("?" + query if query else "")
        delay = self._minimum_interval - (time.monotonic() - self._last_request)
        if delay > 0:
            time.sleep(delay)
        self._last_request = time.monotonic()
        try:
            request = urllib.request.Request(
                self.base_url + target,
                headers={"User-Agent": USER_AGENT, **(headers or {})},
                method="GET",
            )
            if self.before_request is not None:
                self.before_request()
            with self._opener.open(request, timeout=15) as response:
                payload = response.read(MAX_VENUE_RESPONSE_BYTES + 1)
            if len(payload) > MAX_VENUE_RESPONSE_BYTES:
                raise VenueLedgerError("venue ledger response exceeds the size limit")
            return payload
        except VenueLedgerError:
            raise
        except (OSError, ValueError, urllib.error.URLError) as error:
            raise VenueLedgerError("venue ledger request failed") from error


def decimal(value: object, field: str) -> Decimal:
    if isinstance(value, bool | float) or value is None:
        raise VenueLedgerError(f"{field} is not exact decimal input")
    try:
        result = Decimal(str(value))
    except InvalidOperation as error:
        raise VenueLedgerError(f"{field} is not decimal") from error
    if not result.is_finite():
        raise VenueLedgerError(f"{field} is not finite")
    return result


def timestamp_ms(value: object) -> datetime:
    try:
        milliseconds = int(str(value))
    except (ValueError, TypeError) as error:
        raise VenueLedgerError("venue timestamp is invalid") from error
    if milliseconds <= 0:
        raise VenueLedgerError("venue timestamp is not positive")
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=milliseconds)


def period_bounds(start: datetime, end: datetime) -> tuple[int, int]:
    if start.tzinfo is None or end.tzinfo is None or start >= end:
        raise VenueLedgerError("venue coverage requires an ordered timezone-aware interval")
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000) - 1


def rows(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise VenueLedgerError("venue rows are malformed")
    return value
