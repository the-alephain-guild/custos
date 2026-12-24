"""Stage reduce-only conditional stops on a Binance USD-M futures demo account and
record what the venue does with them.

The strategy toolkit keeps more than one reduce-only stop on a position (one for the
whole position, one for a part of it) and replaces a resting stop by placing the new
one first and cancelling the old one once the venue has accepted it. Whether that is
safe is a property of the venue. This probe measures it on a demo or testnet account:

1. ``second_stop_accepted``: a reduce-only stop for a part of the position is
   accepted while a reduce-only stop for the whole position rests;
2. ``triggered_stops_close_to_zero``: when the stops trigger one after another, the
   position closes to zero and is never reversed;
3. ``reduce_only_close_accepted``: a reduce-only market close is accepted while
   reduce-only stops rest;
4. ``client_ids_round_trip``: a stop's client order id comes back unchanged from
   every later query, the history after it triggered included;
5. ``replacement_place_then_cancel``: a new stop is accepted while the old one rests,
   and the old one is then cancelled.

Orders go out in the shape the runner's Binance client gives the toolkit's orders
(NautilusTrader ``guild-v2.0.0rc5+sodex.3``): a stop is a ``STOP_MARKET`` on the algo
order endpoint, reduce-only, triggered on the contract price, its id the toolkit's
slot order id encoded as that client encodes it; a close is a reduce-only ``MARKET``.

Without ``--send`` nothing leaves the machine: the probe runs against an in-process
simulation of the venue and prints the requests it would send. With ``--send`` and
``--i-understand-this-sends-orders`` it trades on the chosen demo or testnet host.
Every other host, the production one included, is refused before a request is built.
``--check-only`` makes the signed reads a run starts with and sends no order;
``--cleanup-only`` (confirmed the same way) cancels every order on the symbol and
closes its position, whoever made them, for an account a run could not clean up.
``--rejudge <result file>`` works out an earlier run's verdicts again from the venue's
answers in its result file, prints them and sends nothing.

Once the stops of the third question trigger, the probe waits up to ``--settle-secs``
(60 by default) for every triggered stop to reach a final status and for the position
the venue reports to equal the one the fills add up to; the venue lags on both. Not
settled by then, the question is inconclusive. Where the position went is read from
the fills; the position the venue reports is the cross-check.

Usage::

    uv run --offline --extra nautilus python -I scripts/binance_demo_stop_probe.py

    uv run --offline --extra nautilus python -I scripts/binance_demo_stop_probe.py \\
      --rejudge <result file>

    env -u all_proxy SOPS_AGE_KEY_FILE=<age key file> \\
      uv run --offline --extra nautilus python -I scripts/binance_demo_stop_probe.py \\
      --send --i-understand-this-sends-orders --venue demo \\
      --key-id <vault key id> --tenant-id <tenant id> --result-file <new file>

The credential comes from the runner's vault; ``CUSTOS_VENUE_PROXY_URL`` is honoured
as the runner honours it. Every request and the venue's answer, as received, is
written to the result file as one JSON line each, followed by the verdicts and the
cleanup report. The key, the secret and request signatures are never written.

A read or a cancel that gets no answer is sent again, up to four more times after
pauses of 1, 2, 4 and 8 seconds, stamped and signed afresh each time; every attempt is
written with its number. An order is sent once: if its answer is lost, it is looked up
by its client id, and the run goes on only if the venue has it.

However the run ends, a failure or an interrupt included, every order the probe
created is cancelled and any position it opened is closed; the result says whether
that succeeded. A second interrupt does not stop the cleanup. The close is reduce-only.
Only where the venue refuses it with nothing resting does the cleanup close with a plain
order, once in a probe's life, and only where the fills of the orders the probe sent add
up to the position the venue reports: that read lags, and a plain order sized by a stale
one opens the other side. Fills of other orders, from before the run as well, are not
counted. ``--cleanup-only`` never closes plainly a position it did not see opened; one
the venue will not reduce is left for the operator.

The cleanup cancels every order on the symbol and closes its whole position, whoever
made them. While a probe runs, no runner may trade the same symbol on the same account:
its orders would be cancelled and its position closed.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from decimal import ROUND_UP, Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from custos_toolkit_nautilus.adapter.orders import align_stop_price_to_tick
from custos_toolkit_nautilus.adapter.protective_order_ids import (
    SlotOrderId,
    owner_token,
    parse_slot_order_id,
)
from custos_toolkit_nautilus.adapter.protective_slots import POSITION_SLOT, validate_slot_name
from nautilus_trader.model import OrderSide

# The hosts orders may be sent to. Nothing else is ever contacted.
VENUE_HOSTS: dict[str, str] = {
    "demo": "https://demo-fapi.binance.com",
    "testnet": "https://testnet.binancefuture.com",
}
_ALLOWED_NETLOCS = frozenset(urllib.parse.urlsplit(url).netloc for url in VENUE_HOSTS.values())

# How the runner's Binance futures client puts a client order id on the wire
# (crates/adapters/binance/src/common/encoder.rs at the pinned tag): an id that is
# neither NautilusTrader's own O-format nor a UUID is sent as prefix + "R" + id when
# it is shorter than 36 minus the prefix, and unchanged otherwise.
NT_FUTURES_BROKER_PREFIX = "x-aHRE4BCj-"
_NT_RAW_SIGNAL = "R"
_VENUE_CLIENT_ID_MAX = 36

# Whose slot orders the probe's ids say they are.
PROBE_STRATEGY_ID = "DemoStopProbe-000"
DEFAULT_PART_SLOT = "add"
# A four-letter part slot is sent without the prefix; used if the venue refuses the
# prefixed id of DEFAULT_PART_SLOT.
FALLBACK_PART_SLOT = "addx"

# Distances of the stops that must not trigger, below the reference price.
_FAR_MAIN = Decimal("0.03")
_FAR_PART = Decimal("0.025")
_FAR_REPLACEMENT = Decimal("0.02")

# An algo order's ``algoStatus`` (BinanceAlgoStatus in crates/adapters/binance at the
# pinned tag): NEW until it triggers, TRIGGERING while it is forwarded to the matching
# engine, TRIGGERED once an order is there, then one of the final four. A stop that
# triggers leaves the open list at once, before it is final.
_STOP_STATUSES_OPEN = frozenset({"NEW", "TRIGGERING"})
_STOP_STATUSES_FINAL = frozenset({"FINISHED", "CANCELED", "EXPIRED", "REJECTED"})
_STOP_STATUSES_TRIGGERED = frozenset({"TRIGGERING", "TRIGGERED", "FINISHED", "REJECTED"})
_IMMEDIATE_TRIGGER = -2021
_REDUCE_ONLY_REJECTED = -2022
# What the venue answers about an order it does not have: -2011 to a cancel, -2013 to
# a query. Either may come back from the algo order endpoint.
_ORDER_UNKNOWN = frozenset({-2011, -2013})


class Verdict(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    INCONCLUSIVE = "inconclusive"


class ProbeRefused(RuntimeError):
    """The probe will not start: nothing has been sent."""


class StageFailed(RuntimeError):
    """A step the rest of the probe depends on did not happen."""


class TransportFailure(RuntimeError):
    """No answer from the venue: whatever the request asked for may or may not be done."""


class ProbeInterrupted(BaseException):
    """SIGTERM, raised like KeyboardInterrupt so the cleanup runs."""


# ---------------------------------------------------------------------------
# Hosts, ids and request shapes
# ---------------------------------------------------------------------------


def base_url_for(venue: str) -> str:
    """The base URL of a demo or testnet venue; anything else is refused."""
    try:
        return VENUE_HOSTS[venue]
    except KeyError:
        raise ProbeRefused(
            f"venue {venue!r} is not one of {sorted(VENUE_HOSTS)}; the production host is "
            "never contacted"
        ) from None


def require_non_live(url: str) -> None:
    """Refuse any URL that is not on a demo or testnet host."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in _ALLOWED_NETLOCS:
        raise ProbeRefused(f"refusing to contact {parts.scheme}://{parts.netloc}")


def nt_wire_client_id(client_order_id: str) -> str:
    """The id the runner's Binance futures client sends for a slot order id."""
    if parse_slot_order_id(client_order_id) is None:
        raise ValueError(f"{client_order_id!r} is not a slot order id")
    budget = _VENUE_CLIENT_ID_MAX - len(NT_FUTURES_BROKER_PREFIX)
    if len(client_order_id) < budget:
        return NT_FUTURES_BROKER_PREFIX + _NT_RAW_SIGNAL + client_order_id
    return client_order_id


def nt_read_client_id(wire: str) -> str:
    """What the client makes of an id the venue hands back."""
    prefix = NT_FUTURES_BROKER_PREFIX + _NT_RAW_SIGNAL
    return wire[len(prefix) :] if wire.startswith(prefix) else wire


class SlotIds:
    """Slot order ids as the toolkit makes them: one cycle per position."""

    def __init__(self, strategy_id: str, now_ms: Callable[[], int]) -> None:
        self.owner = owner_token(strategy_id)
        self._now_ms = now_ms
        self._cycle = 0
        self._started_ms = 0
        self._last = -1

    def new_cycle(self) -> None:
        now = self._now_ms()
        self._cycle = max(now, self._cycle + 1)
        self._started_ms = now
        self._last = -1

    def next(self, slot: str) -> str:
        if slot != POSITION_SLOT:
            validate_slot_name(slot)
        sequence = max(self._now_ms() - self._started_ms, self._last + 1)
        self._last = sequence
        return SlotOrderId(self.owner, self._cycle, sequence, slot).encode()


@dataclass(frozen=True)
class SymbolRules:
    symbol: str
    tick_size: Decimal
    step_size: Decimal
    min_qty: Decimal
    min_notional: Decimal


def rules_from_exchange_info(payload: Any, symbol: str) -> SymbolRules:
    for entry in payload.get("symbols", []) if isinstance(payload, dict) else []:
        if entry.get("symbol") != symbol:
            continue
        if entry.get("contractType") != "PERPETUAL" or entry.get("status") != "TRADING":
            raise ProbeRefused(f"{symbol} is not a perpetual open for trading")
        filters = {f.get("filterType"): f for f in entry.get("filters", [])}
        try:
            lot = filters["LOT_SIZE"]
            market_lot = filters.get("MARKET_LOT_SIZE", lot)
            return SymbolRules(
                symbol=symbol,
                tick_size=_dec(filters["PRICE_FILTER"]["tickSize"]),
                step_size=max(_dec(lot["stepSize"]), _dec(market_lot["stepSize"])),
                min_qty=max(_dec(lot["minQty"]), _dec(market_lot["minQty"])),
                min_notional=_dec(filters["MIN_NOTIONAL"]["notional"]),
            )
        except (KeyError, TypeError) as error:
            raise ProbeRefused(f"{symbol}'s trading rules are incomplete: {error}") from None
    raise ProbeRefused(f"{symbol} is not listed on this venue")


@dataclass(frozen=True)
class Sizing:
    part: Decimal
    position: Decimal

    def notional(self, price: Decimal) -> Decimal:
        return self.position * price


def size_orders(rules: SymbolRules, price: Decimal, headroom: Decimal = Decimal("1.2")) -> Sizing:
    """The smallest part every order clears the venue's minimums with; the position is two."""
    wanted = max(rules.min_qty, rules.min_notional * headroom / price)
    part = (wanted / rules.step_size).quantize(Decimal(1), rounding=ROUND_UP) * rules.step_size
    return Sizing(part=part, position=part * 2)


def fmt(value: Decimal, increment: Decimal) -> str:
    """``value`` on ``increment``'s grid, written the way the venue takes it."""
    exponent = increment.normalize().as_tuple().exponent
    places = max(0, -exponent) if isinstance(exponent, int) else 0
    return f"{value:.{places}f}"


def stop_below(reference: Decimal, fraction: Decimal, tick: Decimal) -> Decimal:
    """A sell stop ``fraction`` below ``reference``, on the tick grid the toolkit uses."""
    return align_stop_price_to_tick(reference * (1 - fraction), tick, OrderSide.SELL)


def stop_request(
    rules: SymbolRules, quantity: Decimal, trigger: Decimal, client_algo_id: str
) -> dict[str, str]:
    """A slot stop protecting a long, as the runner's client sends it."""
    return {
        "symbol": rules.symbol,
        "side": "SELL",
        "type": "STOP_MARKET",
        "algoType": "CONDITIONAL",
        "quantity": fmt(quantity, rules.step_size),
        "triggerPrice": fmt(trigger, rules.tick_size),
        "workingType": "CONTRACT_PRICE",
        "reduceOnly": "true",
        "clientAlgoId": client_algo_id,
    }


def market_request(
    rules: SymbolRules, side: str, quantity: Decimal, client_order_id: str, *, reduce_only: bool
) -> dict[str, str]:
    params = {
        "symbol": rules.symbol,
        "side": side,
        "type": "MARKET",
        "quantity": fmt(quantity, rules.step_size),
        "newClientOrderId": client_order_id,
    }
    if reduce_only:
        params["reduceOnly"] = "true"
    return params


def _dec(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, str | int | Decimal):
        raise TypeError(f"expected a decimal string, got {type(value).__name__}")
    return Decimal(str(value))


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Transport, journal and the venue calls
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Reply:
    status: int
    body: str
    data: Any
    # How many times the request went out before this answer came back.
    attempts: int = 1
    # The request's own answer was lost; this is the answer to the query that settled it.
    confirmed_by_query: bool = False

    @property
    def unknown_after_resend(self) -> bool:
        """The venue does not know the order, and the request had gone out before: an
        earlier attempt may have done what was asked, so only a later query can tell."""
        return self.attempts > 1 and self.code in _ORDER_UNKNOWN

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300 and not (
            isinstance(self.data, dict)
            and isinstance(self.data.get("code"), int)
            and self.data["code"] < 0
        )

    @property
    def code(self) -> int | None:
        if isinstance(self.data, dict) and isinstance(self.data.get("code"), int):
            return self.data["code"]
        return None


class Transport(Protocol):
    def send(self, method: str, path: str, params: Mapping[str, str], *, signed: bool) -> Reply: ...


def parse_body(body: str) -> Any:
    try:
        return json.loads(body, parse_float=Decimal)
    except json.JSONDecodeError:
        return None


def sign(query: str, secret: str, key_type: str) -> str:
    """Binance's signature of a signed request's query string."""
    if key_type == "HMAC":
        return hmac.new(secret.encode(), query.encode("ascii"), hashlib.sha256).hexdigest()
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = serialization.load_pem_private_key(secret.encode(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ProbeRefused("the vault secret is a PEM key but not an Ed25519 one")
    return base64.b64encode(key.sign(query.encode("ascii"))).decode("ascii")


class SignedRest:
    """Signed REST calls to one demo or testnet host, over the runner's venue route."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None,
        api_secret: str | None,
        opener: urllib.request.OpenerDirector,
        now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
    ) -> None:
        require_non_live(base_url)
        self._base_url = base_url
        self._api_key = api_key
        self._secret = api_secret
        self._key_type = (
            "ED25519" if api_secret is not None and api_secret.startswith("-----BEGIN") else "HMAC"
        )
        self._opener = opener
        self._now_ms = now_ms
        self.offset_ms = 0

    def send(self, method: str, path: str, params: Mapping[str, str], *, signed: bool) -> Reply:
        query = urllib.parse.urlencode(dict(params))
        headers = {"Accept": "application/json"}
        if signed:
            if self._api_key is None or self._secret is None:
                raise ProbeRefused("a signed request needs the vault credential")
            stamped = dict(params)
            stamped["recvWindow"] = "5000"
            stamped["timestamp"] = str(self._now_ms() + self.offset_ms)
            query = urllib.parse.urlencode(stamped)
            signature = urllib.parse.quote(sign(query, self._secret, self._key_type), safe="")
            query = f"{query}&signature={signature}"
            headers["X-MBX-APIKEY"] = self._api_key
        url = f"{self._base_url}{path}" + (f"?{query}" if query else "")
        require_non_live(url)
        # Parameters travel in the query string, which Binance takes for every method;
        # a POST carries an empty form body.
        data = b"" if method == "POST" else None
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=10) as response:
                status, raw = response.status, response.read(1 << 22)
        except urllib.error.HTTPError as error:
            status, raw = error.code, error.read(1 << 16)
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise TransportFailure(f"{method} {path}: {type(error).__name__}") from None
        body = raw.decode("utf-8", errors="replace")
        return Reply(status, body, parse_body(body))


class Journal:
    """One JSON line per event, written and synced as it happens."""

    def __init__(self, path: Path | None, echo: Callable[[str], None] | None = None) -> None:
        self._file = open(path, "x", encoding="utf-8") if path is not None else None
        self._echo = echo
        self._count = 0
        self.records: list[dict[str, Any]] = []

    def write(self, kind: str, **fields: Any) -> None:
        self._count += 1
        record = {"n": self._count, "at": _utc_now(), "kind": kind, **fields}
        self.records.append(record)
        line = json.dumps(record, default=str, ensure_ascii=False)
        if self._file is not None:
            self._file.write(line + "\n")
            self._file.flush()
            os.fsync(self._file.fileno())
        if self._echo is not None:
            self._echo(line)

    def close(self) -> None:
        if self._file is not None:
            self._file.close()


# Bodies larger than this are summarised in the journal by length and digest.
_BODY_KEPT = 1 << 16

# A read or a cancel that gets no answer is sent again after each of these pauses, in
# seconds, freshly stamped and signed; an order is never sent twice.
RETRY_PAUSES: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0)
_RESENT_METHODS = frozenset({"GET", "DELETE"})


class Venue:
    """Venue calls, each written to the journal with the venue's answer as received."""

    def __init__(
        self,
        transport: Transport,
        journal: Journal,
        *,
        sleep: Callable[[float], None] = time.sleep,
        pauses: tuple[float, ...] = RETRY_PAUSES,
    ) -> None:
        self._transport = transport
        self._journal = journal
        self._sleep = sleep
        self._pauses = pauses

    def call(
        self, label: str, method: str, path: str, params: Mapping[str, str], *, signed: bool = True
    ) -> Reply:
        """One request and its answer. A read or a cancel left unanswered is sent again
        after each of the pauses, every attempt journalled with its number; once they are
        used up the failure is raised. Any other request goes out once."""
        pauses = self._pauses if method in _RESENT_METHODS else ()
        attempt = 1
        while True:
            self._journal.write(
                "request",
                label=label,
                method=method,
                path=path,
                params=dict(params),
                attempt=attempt,
            )
            try:
                # The transport stamps and signs each attempt afresh.
                reply = self._transport.send(method, path, params, signed=signed)
            except TransportFailure as error:
                self._journal.write(
                    "reply", label=label, attempt=attempt, transport_error=str(error)
                )
                if attempt > len(pauses):
                    raise
                self._sleep(pauses[attempt - 1])
                attempt += 1
                continue
            break
        if len(reply.body) > _BODY_KEPT:
            body: dict[str, Any] = {
                "length": len(reply.body),
                "sha256": hashlib.sha256(reply.body.encode()).hexdigest(),
            }
            self._journal.write(
                "reply", label=label, attempt=attempt, status=reply.status, body_summary=body
            )
        else:
            self._journal.write(
                "reply", label=label, attempt=attempt, status=reply.status, body=reply.body
            )
        return replace(reply, attempts=attempt)

    def place(
        self,
        label: str,
        path: str,
        params: Mapping[str, str],
        *,
        lookup: tuple[str, Mapping[str, str]],
    ) -> Reply:
        """Send an order once. If its answer is lost, the order is looked up by the client
        id it went out with: found, the venue accepted it and the run goes on; otherwise
        the failure stands. It is never sent again, so it never needs a second id."""
        try:
            return self.call(label, "POST", path, params)
        except TransportFailure:
            # Give a request that did arrive time to be booked before asking for it.
            if self._pauses:
                self._sleep(self._pauses[0])
            lookup_path, lookup_params = lookup
            found = self.call(
                f"{label}, looked up after its answer was lost", "GET", lookup_path, lookup_params
            )
            if found.ok:
                outcome = "accepted, confirmed by query"
            elif found.code in _ORDER_UNKNOWN:
                outcome = "not found by query"
            else:
                outcome = "query inconclusive"
            self.note(
                "order answer lost",
                label=label,
                outcome=outcome,
                lookup_status=found.status,
                lookup_code=found.code,
            )
            if found.ok:
                return replace(found, confirmed_by_query=True)
            raise

    def note(self, kind: str, **fields: Any) -> None:
        self._journal.write(kind, **fields)


# ---------------------------------------------------------------------------
# The probe
# ---------------------------------------------------------------------------


@dataclass
class Settings:
    symbol: str = "ETHUSDT"
    part_slot: str = DEFAULT_PART_SLOT
    max_position_notional: Decimal = Decimal("150")
    trigger_gap: Decimal = Decimal("0.0005")
    trigger_spacing_ticks: int = 2
    trigger_wait_secs: float = 900.0
    # How long triggered stops and the position read are given to settle.
    settle_secs: float = 60.0
    poll_secs: float = 2.0
    max_rearms: int = 10
    rearm_factor: Decimal = Decimal(3)


@dataclass
class Stop:
    label: str
    slot: str
    custos_id: str
    wire_id: str
    quantity: Decimal
    trigger: Decimal
    accepted: bool = False


@dataclass
class Findings:
    second_stop: dict[str, Any] = field(default_factory=dict)
    replacement: dict[str, Any] = field(default_factory=dict)
    close: dict[str, Any] = field(default_factory=dict)
    ids: list[dict[str, Any]] = field(default_factory=list)
    triggers: dict[str, Any] = field(default_factory=dict)
    aborted: str | None = None


class Probe:
    def __init__(
        self,
        venue: Venue,
        settings: Settings,
        *,
        now_ms: Callable[[], int],
        sleep: Callable[[float], None],
        monotonic: Callable[[], float],
    ) -> None:
        self.venue = venue
        self.settings = settings
        self.findings = Findings()
        self._now_ms = now_ms
        self._sleep = sleep
        self._monotonic = monotonic
        self.ids = SlotIds(PROBE_STRATEGY_ID, now_ms)
        self.run_token = format(now_ms() % 36**6, "x")[-6:]
        self._order_count = 0
        self.rules: SymbolRules | None = None
        self.sizing: Sizing | None = None
        self.started_ms = now_ms()
        # Every order the probe sent. The cleanup acts on whatever rests on the symbol,
        # which is only the probe's: the preflight requires nothing to rest before.
        self.created_algo_ids: list[str] = []
        self.created_order_ids: list[str] = []
        # The cleanup closes with a plain order at most once in a probe's life.
        self._plain_close_used = False

    # -- plumbing -----------------------------------------------------------

    @property
    def _rules(self) -> SymbolRules:
        assert self.rules is not None
        return self.rules

    @property
    def _sizing(self) -> Sizing:
        assert self.sizing is not None
        return self.sizing

    def _get(self, label: str, path: str, **params: str) -> Any:
        reply = self.venue.call(label, "GET", path, params)
        if not reply.ok:
            raise StageFailed(f"{label}: HTTP {reply.status} code {reply.code}")
        return reply.data

    def _order_id(self, role: str) -> str:
        self._order_count += 1
        return f"dsp{self.run_token}{role}{self._order_count}"

    def last_price(self) -> Decimal:
        data = self._get("last price", "/fapi/v1/ticker/price", symbol=self._rules.symbol)
        return _dec(data["price"])

    def position(self) -> Decimal:
        rows = self._get("position", "/fapi/v2/positionRisk", symbol=self._rules.symbol)
        total = Decimal(0)
        for row in rows if isinstance(rows, list) else []:
            if row.get("symbol") == self._rules.symbol:
                total += _dec(row["positionAmt"])
        return total

    def open_algo_orders(self) -> list[dict[str, Any]]:
        data = self._get("open algo orders", "/fapi/v1/openAlgoOrders", symbol=self._rules.symbol)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def open_orders(self) -> list[dict[str, Any]]:
        data = self._get("open orders", "/fapi/v1/openOrders", symbol=self._rules.symbol)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def wait_for_position(self, expected: Decimal, secs: float = 10.0) -> Decimal:
        deadline = self._monotonic() + secs
        amount = self.position()
        while amount != expected and self._monotonic() < deadline:
            self._sleep(0.5)
            amount = self.position()
        return amount

    def market(self, label: str, side: str, quantity: Decimal, *, reduce_only: bool) -> Reply:
        order_id = self._order_id("c" if reduce_only else "e")
        self.created_order_ids.append(order_id)
        params = market_request(self._rules, side, quantity, order_id, reduce_only=reduce_only)
        lookup = {"symbol": self._rules.symbol, "origClientOrderId": order_id}
        return self.venue.place(label, "/fapi/v1/order", params, lookup=("/fapi/v1/order", lookup))

    def place_stop(
        self, label: str, slot: str, quantity: Decimal, trigger: Decimal
    ) -> tuple[Stop, Reply]:
        custos_id = self.ids.next(slot)
        stop = Stop(label, slot, custos_id, nt_wire_client_id(custos_id), quantity, trigger)
        self.created_algo_ids.append(stop.wire_id)
        reply = self.venue.place(
            label,
            "/fapi/v1/algoOrder",
            stop_request(self._rules, quantity, trigger, stop.wire_id),
            lookup=("/fapi/v1/algoOrder", {"clientAlgoId": stop.wire_id}),
        )
        stop.accepted = reply.ok
        return stop, reply

    def cancel_stop(self, label: str, stop: Stop) -> Reply:
        """Cancel a stop. A resent cancel the venue answers with "unknown order" says
        nothing by itself, since the lost attempt may have cancelled it: the stop's state
        decides, and a cancelled stop is reported as cancelled, confirmed by that query."""
        reply = self.venue.call(
            label, "DELETE", "/fapi/v1/algoOrder", {"clientAlgoId": stop.wire_id}
        )
        if not reply.unknown_after_resend:
            return reply
        state = self.query_stop(f"{label}, state after a resent cancel", stop)
        status = _field(state, "algoStatus")
        self.venue.note("cancel answer lost", label=label, algo_status=status)
        if status == "CANCELED":
            return replace(state, confirmed_by_query=True)
        return reply

    def query_stop(self, label: str, stop: Stop) -> Reply:
        return self.venue.call(label, "GET", "/fapi/v1/algoOrder", {"clientAlgoId": stop.wire_id})

    def open_long(self, label: str) -> str | None:
        """Open the stage's long; the venue's id of the entry order."""
        self.ids.new_cycle()
        reply = self.market(label, "BUY", self._sizing.position, reduce_only=False)
        if not reply.ok:
            raise StageFailed(f"{label} refused: code {reply.code}")
        amount = self.wait_for_position(self._sizing.position)
        if amount != self._sizing.position:
            raise StageFailed(f"{label}: position is {amount}, expected {self._sizing.position}")
        order_id = _field(reply, "orderId")
        return None if order_id is None else str(order_id)

    # -- preflight ------------------------------------------------------------

    def prepare(self, offset_setter: Callable[[int], None] | None) -> None:
        """The venue's clock and the symbol's trading rules; public reads only."""
        server = self.venue.call("server time", "GET", "/fapi/v1/time", {}, signed=False)
        if server.ok and isinstance(server.data, dict) and offset_setter is not None:
            offset_setter(int(server.data["serverTime"]) - self._now_ms())
        info = self.venue.call("exchange info", "GET", "/fapi/v1/exchangeInfo", {}, signed=False)
        if not info.ok:
            raise ProbeRefused(f"exchange info unavailable: HTTP {info.status}")
        self.rules = rules_from_exchange_info(info.data, self.settings.symbol)

    def preflight(self, offset_setter: Callable[[int], None] | None) -> None:
        """Everything a run needs to be true before its first order; signed reads only."""
        s = self.settings
        self.prepare(offset_setter)
        dual = self._get("position mode", "/fapi/v1/positionSide/dual")
        if not isinstance(dual, dict) or dual.get("dualSidePosition") is not False:
            raise ProbeRefused("the account must be in one-way position mode")
        if self.position() != 0:
            raise ProbeRefused(f"the account holds a {s.symbol} position; it must be flat")
        if self.open_orders() or self.open_algo_orders():
            raise ProbeRefused(f"the account has {s.symbol} orders resting; there must be none")
        price = self.last_price()
        self.sizing = size_orders(self._rules, price)
        notional = self._sizing.notional(price)
        self.venue.note(
            "sizing",
            symbol=s.symbol,
            reference_price=price,
            part_quantity=self._sizing.part,
            position_quantity=self._sizing.position,
            position_notional=notional,
            rules=self._rules.__dict__,
        )
        if notional > s.max_position_notional:
            raise ProbeRefused(
                f"the smallest position the venue allows is worth {notional}, above "
                f"--max-position-notional {s.max_position_notional}"
            )

    # -- stage 1: a second stop, replacement, ids; stage 2: close with stops ----

    def stage_stops_and_close(self) -> None:
        rules, sizing, f = self._rules, self._sizing, self.findings
        self.open_long("stage 1 entry")
        price = self.last_price()
        main, reply = self.place_stop(
            "stage 1 main stop",
            POSITION_SLOT,
            sizing.position,
            stop_below(price, _FAR_MAIN, rules.tick_size),
        )
        f.second_stop["main"] = _reply_fact(reply)
        if not main.accepted:
            raise StageFailed("the first stop was refused")
        resting = {row.get("clientAlgoId") for row in self.open_algo_orders()}
        f.second_stop["main_resting_before_part"] = main.wire_id in resting

        part, reply = self.place_stop(
            "stage 1 part stop",
            self.settings.part_slot,
            sizing.part,
            stop_below(price, _FAR_PART, rules.tick_size),
        )
        f.second_stop["part"] = _reply_fact(reply) | {"wire_id_length": len(part.wire_id)}
        if not part.accepted and len(part.wire_id) == _VENUE_CLIENT_ID_MAX:
            # The prefixed id is exactly the venue's maximum; try an id sent bare, so
            # that the rest of the probe does not hang on the id length alone.
            part, reply = self.place_stop(
                "stage 1 part stop, bare id",
                FALLBACK_PART_SLOT,
                sizing.part,
                stop_below(price, _FAR_PART, rules.tick_size),
            )
            f.second_stop["part_bare_id"] = _reply_fact(reply)
            # Refused at 36 characters and accepted bare: the length was the reason.
            f.second_stop["part_id_at_maximum_refused"] = part.accepted
            if part.accepted:
                self.settings.part_slot = FALLBACK_PART_SLOT
                self.venue.note("part slot changed", part_slot=FALLBACK_PART_SLOT)
        f.second_stop["part_accepted"] = part.accepted
        for stop in (main, part):
            if stop.accepted:
                self.check_ids("stage 1", stop, expect_status="NEW")

        replacing, reply = self.place_stop(
            "stage 1 replacing main stop",
            POSITION_SLOT,
            sizing.position,
            stop_below(price, _FAR_REPLACEMENT, rules.tick_size),
        )
        f.replacement["replacing"] = _reply_fact(reply)
        if replacing.accepted:
            self.check_ids("stage 1", replacing, expect_status="NEW")
            cancelled = self.cancel_stop("stage 1 cancel replaced main stop", main)
            f.replacement["cancel_old"] = _reply_fact(cancelled)
            resting = {row.get("clientAlgoId") for row in self.open_algo_orders()}
            f.replacement["resting_after"] = sorted(str(r) for r in resting)
            f.replacement["old_gone"] = main.wire_id not in resting
            f.replacement["new_resting"] = replacing.wire_id in resting
            old_state = self.query_stop("stage 1 replaced main stop state", main)
            f.replacement["old_status"] = _field(old_state, "algoStatus")
        stops = [s for s in (main, part, replacing) if s.accepted]

        # Stage 2: the position is closed with a reduce-only market order while
        # reduce-only stops rest, as a stop of the strategy would have to.
        live = [
            s
            for s in stops
            if s.wire_id in {row.get("clientAlgoId") for row in self.open_algo_orders()}
        ]
        f.close["stops_resting"] = [s.label for s in live]
        f.close["resting_quantity"] = sum((s.quantity for s in live), Decimal(0))
        f.close["position"] = sizing.position
        reply = self.market("stage 2 reduce-only close", "SELL", sizing.position, reduce_only=True)
        f.close["first"] = _reply_fact(reply)
        if reply.ok:
            f.close["position_after"] = self.wait_for_position(Decimal(0))
            after = {row.get("clientAlgoId") for row in self.open_algo_orders()}
            f.close["stops_resting_when_flat"] = [s.label for s in live if s.wire_id in after]
        else:
            # The runner's shutdown cancels resting protection before it closes; see
            # whether that is what lets the close through.
            for stop in live:
                self.cancel_stop(f"stage 2 cancel {stop.label}", stop)
            retry = self.market(
                "stage 2 reduce-only close, stops cancelled",
                "SELL",
                sizing.position,
                reduce_only=True,
            )
            f.close["after_cancelling_stops"] = _reply_fact(retry)
            f.close["position_after"] = self.wait_for_position(Decimal(0))
        for stop in stops:
            state = self.query_stop(f"stage 2 {stop.label} final state", stop)
            if _field(state, "algoStatus") in _STOP_STATUSES_OPEN:
                self.cancel_stop(f"stage 2 cancel leftover {stop.label}", stop)
        if self.position() != 0:
            raise StageFailed("stage 2 left a position")

    # -- stage 3: stops that trigger one after another ------------------------

    def _trigger_levels(self, reference: Decimal) -> tuple[Decimal, Decimal, Decimal]:
        rules, s = self._rules, self.settings
        first = stop_below(reference, s.trigger_gap, rules.tick_size)
        if first >= reference:
            first = reference - rules.tick_size
        spacing = rules.tick_size * s.trigger_spacing_ticks
        return first, first - spacing, first - 2 * spacing

    def _place_trio(self, reference: Decimal, round_: int) -> list[Stop]:
        """Main stop (farthest), the part stop (nearest), and a replacing main stop between.

        Placed in that order, the way they come about: the main stop on entry, the
        part stop with an add, the replacing stop while the old one still rests.
        """
        sizing = self._sizing
        for attempt in range(3):
            first, second, third = self._trigger_levels(reference)
            levels = (
                ("main", POSITION_SLOT, sizing.position, third),
                ("part", self.settings.part_slot, sizing.part, first),
                ("replacing main", POSITION_SLOT, sizing.position, second),
            )
            placed: list[Stop] = []
            for name, slot, quantity, trigger in levels:
                stop, reply = self.place_stop(
                    f"stage 3 round {round_} {name} stop", slot, quantity, trigger
                )
                if reply.code == _IMMEDIATE_TRIGGER:
                    break
                if not stop.accepted:
                    raise StageFailed(f"stage 3 {name} stop refused: code {reply.code}")
                placed.append(stop)
            else:
                return placed
            # The price moved through a level before the stop arrived: start over.
            for stop in placed:
                self.cancel_stop(f"stage 3 withdraw {stop.label} (attempt {attempt})", stop)
            reference = self.last_price()
        raise StageFailed("stage 3 stops would trigger immediately three times")

    def stage_triggers(self) -> None:
        f, s, sizing = self.findings.triggers, self.settings, self._sizing
        # A minute early, for the difference between this clock and the venue's; the
        # fills are read from the entry on, so the earlier stage's do not count.
        stage_started = self._now_ms() - 60_000
        f["entry_order_id"] = self.open_long("stage 3 entry")
        reference = self.last_price()
        stops = self._place_trio(reference, 0)
        f["stops"] = {stop.label: _stop_fact(stop) for stop in stops}
        everyone = list(stops)
        rearms = 0
        lowest = sizing.position
        deadline = self._monotonic() + s.trigger_wait_secs
        while True:
            amount = self.position()
            lowest = min(lowest, amount)
            open_ids = {row.get("clientAlgoId") for row in self.open_algo_orders()}
            ours_open = [stop for stop in stops if stop.wire_id in open_ids]
            if amount < 0:
                f["reversed_while_waiting"] = amount
                break
            if not ours_open:
                break
            if self._monotonic() >= deadline:
                f["timed_out_with_open"] = [stop.label for stop in ours_open]
                break
            price = self.last_price()
            if (
                len(ours_open) == len(stops)
                and amount == sizing.position
                and rearms < s.max_rearms
                and price - reference > (reference - stops[1].trigger) * s.rearm_factor
            ):
                # Nothing has triggered and the market moved away: move the stops up
                # the way the toolkit moves one, the new ones first.
                rearms += 1
                replacements = self._place_trio(price, rearms)
                for old in stops:
                    self.cancel_stop(f"stage 3 round {rearms} cancel {old.label}", old)
                stops, reference = replacements, price
                everyone.extend(replacements)
                f["stops"] = {stop.label: _stop_fact(stop) for stop in stops}
            self._sleep(s.poll_secs)
        f["rearms"] = rearms
        states = self._settle(stops, stage_started, lowest)
        self._collect_trigger_evidence(stops, everyone, states, stage_started)

    def _settle(
        self, stops: list[Stop], since_ms: int, lowest_reading: Decimal
    ) -> dict[str, Mapping[str, Any] | None]:
        """Wait until every stop that triggered is in a final status and the position
        the venue reports is the one the fills add up to, or ``settle_secs`` have passed.

        A triggered stop leaves the open list while it is still being forwarded, and
        the position read lags the fills by seconds: judged before both settle, a
        closing position reads as one left open. Returns each stop's last state.
        """
        f, s, symbol = self.findings.triggers, self.settings, self._rules.symbol
        started = self._monotonic()
        while True:
            states = {
                stop.label: _state(self.query_stop(f"{stop.label} state", stop)) for stop in stops
            }
            fills = self.venue.call(
                "stage 3 fills",
                "GET",
                "/fapi/v1/userTrades",
                {"symbol": symbol, "startTime": str(since_ms)},
            )
            path = running_position(fills.data, f.get("entry_order_id"))
            reading = self.position()
            lowest_reading = min(lowest_reading, reading)
            settlement = settlement_of(states, reading, path)
            waited = self._monotonic() - started
            if settlement["settled"] or waited >= s.settle_secs:
                break
            self._sleep(s.poll_secs)
        f["lowest_position_reading"] = lowest_reading
        f["final_position_reading"] = reading
        f["running_position"] = path
        f["settlement"] = settlement | {"waited_secs": waited, "limit_secs": s.settle_secs}
        self.venue.note("settlement", **f["settlement"])
        return states

    def _collect_trigger_evidence(
        self,
        stops: list[Stop],
        everyone: list[Stop],
        states: Mapping[str, Mapping[str, Any] | None],
        since_ms: int,
    ) -> None:
        f, rules = self.findings.triggers, self._rules
        outcomes: dict[str, dict[str, Any]] = {}
        for stop in stops:
            outcome = stop_outcome(stop.quantity, states.get(stop.label))
            actual = outcome["actual_order_id"]
            if _has_id(actual):
                order = self.venue.call(
                    f"{stop.label} triggered order",
                    "GET",
                    "/fapi/v1/order",
                    {"symbol": rules.symbol, "orderId": str(actual)},
                )
                if order.ok and isinstance(order.data, dict):
                    outcome["triggered_order"] = triggered_order_fact(order.data)
            outcomes[stop.label] = outcome
            self.check_ids("stage 3", stop, expect_status=None)
        f["outcomes"] = outcomes
        history = self.venue.call(
            "stage 3 algo order history",
            "GET",
            "/fapi/v1/allAlgoOrders",
            {"symbol": rules.symbol, "startTime": str(since_ms)},
        )
        listed = {
            row.get("clientAlgoId")
            for row in (history.data if isinstance(history.data, list) else [])
            if isinstance(row, dict)
        }
        f["history_has_every_id"] = all(stop.wire_id in listed for stop in everyone)

    # -- ids --------------------------------------------------------------------

    def check_ids(self, stage: str, stop: Stop, *, expect_status: str | None) -> None:
        fact: dict[str, Any] = {
            "stage": stage,
            "stop": stop.label,
            "custos_id": stop.custos_id,
            "wire_id": stop.wire_id,
        }
        name = stop.label if stop.label.startswith(stage) else f"{stage} {stop.label}"
        single = self.query_stop(f"{name} by id", stop)
        fact["query_returned"] = _field(single, "clientAlgoId")
        fact["query_status"] = _field(single, "algoStatus")
        if expect_status is not None:
            rows = self.open_algo_orders()
            listed = [
                row.get("clientAlgoId") for row in rows if row.get("clientAlgoId") == stop.wire_id
            ]
            fact["open_list_returned"] = listed[0] if listed else None
        returned = [v for k, v in fact.items() if k in ("query_returned", "open_list_returned")]
        fact["unchanged"] = bool(returned) and all(value == stop.wire_id for value in returned)
        read_back = nt_read_client_id(str(fact["query_returned"]))
        parsed = parse_slot_order_id(read_back)
        fact["client_reads_back"] = read_back == stop.custos_id
        fact["slot_read_back"] = parsed.slot if parsed is not None else None
        self.findings.ids.append(fact)

    # -- cleanup ----------------------------------------------------------------

    def clean_up(self, *, everything: bool = False) -> dict[str, Any]:
        """Cancel every order the probe left resting and close any position it opened.

        With ``everything`` the symbol's orders and position are cleared whoever made
        them: the recovery for a run that could not clean up after itself.
        """
        report: dict[str, Any] = {"cancelled": [], "failures": []}
        if self.rules is None:
            report["ok"] = everything is False
            report["note"] = "the symbol's rules were never read; nothing was sent"
            return report
        if not everything and not (self.created_algo_ids or self.created_order_ids):
            # Nothing of the probe's can rest: the account is left exactly as found,
            # even when the preflight refused it for holding something.
            report["ok"] = True
            report["note"] = "no order was sent"
            return report
        symbol = self._rules.symbol
        for attempt in range(3):
            try:
                for row in self.open_algo_orders():
                    wire = row.get("clientAlgoId")
                    reply = self.venue.call(
                        f"cleanup cancel stop {wire}",
                        "DELETE",
                        "/fapi/v1/algoOrder",
                        {"clientAlgoId": str(wire)} if wire else {"algoId": str(row.get("algoId"))},
                    )
                    _record_cleanup_cancel(report, reply, str(wire))
                for row in self.open_orders():
                    reply = self.venue.call(
                        f"cleanup cancel order {row.get('clientOrderId')}",
                        "DELETE",
                        "/fapi/v1/order",
                        {"symbol": symbol, "orderId": str(row.get("orderId"))},
                    )
                    _record_cleanup_cancel(report, reply, str(row.get("clientOrderId")))
                amount = self.position()
                if amount != 0:
                    side = "SELL" if amount > 0 else "BUY"
                    reply = self.market("cleanup close", side, abs(amount), reduce_only=True)
                    if reply.code == _REDUCE_ONLY_REJECTED and not self.open_algo_orders():
                        # Nothing rests to account for the refusal. A plain order closes
                        # the exact amount, once, as the runner does -- and only where
                        # the fills of the probe's own orders add up to the position read:
                        # a read that lags a stop the venue triggered would have it open
                        # the other side.
                        skipped = self._plain_close_refused_by(amount, everything=everything)
                        if skipped is None:
                            self._plain_close_used = True
                            reply = self.market(
                                "cleanup plain close", side, abs(amount), reduce_only=False
                            )
                        else:
                            report["plain_close_skipped"] = skipped
                    report["close"] = _reply_fact(reply)
                    self.wait_for_position(Decimal(0))
                remaining_stops = self.open_algo_orders()
                remaining_orders = self.open_orders()
                final = self.position()
                report.update(
                    remaining_stops=[row.get("clientAlgoId") for row in remaining_stops],
                    remaining_orders=[row.get("clientOrderId") for row in remaining_orders],
                    final_position=final,
                )
                report["ok"] = not remaining_stops and not remaining_orders and final == 0
                if report["ok"]:
                    return report
            except (TransportFailure, StageFailed) as error:
                report["failures"].append(f"attempt {attempt}: {error}")
            self._sleep(2.0)
        report["ok"] = False
        return report

    def _plain_close_refused_by(self, amount: Decimal, *, everything: bool) -> str | None:
        """Why the cleanup may not close ``amount`` with a plain order; None where it may.

        Once per probe, whatever happens to that order, and never in a cleanup of the
        whole symbol (``--cleanup-only``), whose position the probe did not open. And only
        where the position read is borne out by the fills of the orders this probe sent,
        which it sent flat: the read lags the venue, and a plain order sized by a stale
        read reverses the position. A fill of any other order is not counted, one from
        before the run included. A fill or an order that cannot be read refuses it."""
        if self._plain_close_used:
            return "the plain close was used once already"
        if everything:
            return "a cleanup of the whole symbol does not close a position plainly"
        try:
            own = self._own_venue_order_ids()
            fills = self.venue.call(
                "cleanup fills",
                "GET",
                "/fapi/v1/userTrades",
                {"symbol": self._rules.symbol, "startTime": str(self.started_ms - 60_000)},
            )
        except TransportFailure:
            return "the fills could not be read"
        if own is None:
            return "the probe's own orders could not be read"
        if not fills.ok or not isinstance(fills.data, list):
            return "the fills could not be read"
        from_fills = Decimal(0)
        for row in fills.data:
            if not isinstance(row, dict):
                return "the fills could not be read"
            if str(row.get("orderId")) not in own:
                continue
            side = row.get("side")
            try:
                quantity = _dec(row.get("qty"))
            except (TypeError, ArithmeticError):
                return "the fills could not be read"
            if side not in ("BUY", "SELL") or not quantity.is_finite():
                return "the fills could not be read"
            from_fills += quantity if side == "BUY" else -quantity
        if from_fills != amount:
            return f"the position read {amount} differs from the fills' {from_fills}"
        return None

    def _own_venue_order_ids(self) -> set[str] | None:
        """The venue's ids of the orders this probe sent, and of those its stops became
        once they triggered; None where one cannot be read. One the venue does not know
        never reached it and has no fill."""
        own: set[str] = set()
        symbol = self._rules.symbol
        for client_id in self.created_order_ids:
            reply = self.venue.call(
                f"cleanup order {client_id}",
                "GET",
                "/fapi/v1/order",
                {"symbol": symbol, "origClientOrderId": client_id},
            )
            if reply.code in _ORDER_UNKNOWN:
                continue
            order_id = _field(reply, "orderId")
            if not reply.ok or not _has_id(order_id):
                return None
            own.add(str(order_id))
        for wire in self.created_algo_ids:
            reply = self.venue.call(
                f"cleanup stop {wire}", "GET", "/fapi/v1/algoOrder", {"clientAlgoId": wire}
            )
            if reply.code in _ORDER_UNKNOWN:
                continue
            if not reply.ok or not isinstance(reply.data, dict):
                return None
            actual = reply.data.get("actualOrderId")
            if _has_id(actual):
                own.add(str(actual))
            elif reply.data.get("algoStatus") in _STOP_STATUSES_TRIGGERED - {"REJECTED"}:
                # Triggered, and the order it became is not known: its fills cannot be told.
                return None
        return own


def _record_cleanup_cancel(report: dict[str, Any], reply: Reply, name: str) -> None:
    """File a cleanup cancel by its answer. "Unknown order" to a resent cancel is neither
    a cancel nor a failure: the lists read after the cancels decide."""
    if reply.ok:
        report["cancelled"].append(name)
    elif reply.unknown_after_resend:
        report.setdefault("cancel_answer_lost", []).append(name)
    else:
        report["failures"].append(name)


def running_position(trades: Any, entry_order_id: str | None) -> dict[str, Any]:
    """The position after each fill from the entry's first fill on, in the venue's order.

    The stage starts flat, so the sum from the entry on is the position. Without the
    entry among the fills the path cannot be told, and is reported as unknown.
    """
    rows = [row for row in trades if isinstance(row, dict)] if isinstance(trades, list) else []
    rows.sort(key=lambda row: (int(row.get("time", 0)), int(row.get("id", 0))))
    starts = [n for n, row in enumerate(rows) if str(row.get("orderId")) == entry_order_id]
    if entry_order_id is None or not starts:
        return {"fills": len(rows), "path": None, "lowest": None, "final": None}
    rows = rows[starts[0] :]
    amount, lowest, path = Decimal(0), Decimal(0), []
    for row in rows:
        quantity = _dec(row["qty"])
        amount += quantity if row.get("side") == "BUY" else -quantity
        lowest = min(lowest, amount)
        path.append(str(amount))
    return {"fills": len(rows), "path": path, "lowest": lowest, "final": amount}


def _has_id(value: Any) -> bool:
    return value not in (None, "", 0, "0")


def _state(reply: Reply) -> dict[str, Any] | None:
    """A stop's state as the venue answered it; None when it did not."""
    return reply.data if reply.ok and isinstance(reply.data, dict) else None


def stop_outcome(quantity: Decimal, state: Mapping[str, Any] | None) -> dict[str, Any]:
    """What became of a stop, from its last state. ``quantity`` is what the stop was
    sent for; ``venue_quantity`` is what the venue says it is for, which it lowers to
    what is left of the position once other stops have filled."""
    state = state or {}
    outcome: dict[str, Any] = {
        "status": state.get("algoStatus"),
        "actual_order_id": state.get("actualOrderId"),
        "client_algo_id": state.get("clientAlgoId"),
        "quantity": quantity,
        "venue_quantity": state.get("quantity"),
        "trigger_time": state.get("triggerTime"),
    }
    if state.get("rejectReason"):
        outcome["reject_reason"] = state["rejectReason"]
    return outcome


def triggered_order_fact(order: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "status": order.get("status"),
        "client_order_id": order.get("clientOrderId"),
        "executed_qty": order.get("executedQty"),
        "reduce_only": order.get("reduceOnly"),
        "orig_type": order.get("origType"),
    }


def settlement_of(
    states: Mapping[str, Mapping[str, Any] | None],
    reading: Decimal | None,
    path: Mapping[str, Any],
) -> dict[str, Any]:
    """Whether the stops and the position have settled: no stop is between triggering
    and a final status (a stop the venue did not answer for counts as unsettled), and
    the position read agrees with the position the fills add up to."""
    not_final = {
        label: (state or {}).get("algoStatus")
        for label, state in states.items()
        if (state or {}).get("algoStatus") not in _STOP_STATUSES_FINAL | {"NEW"}
    }
    from_fills = path.get("final")
    agree = reading is not None and from_fills is not None and _dec(reading) == _dec(from_fills)
    return {
        "settled": not not_final and agree,
        "stops_not_final": not_final,
        "position_reading": reading,
        "position_from_fills": from_fills,
        "reading_agrees_with_fills": agree,
    }


def _reply_fact(reply: Reply) -> dict[str, Any]:
    fact: dict[str, Any] = {"accepted": reply.ok, "status": reply.status}
    if reply.confirmed_by_query:
        fact["confirmed_by_query"] = True
    if reply.code is not None:
        fact["code"] = reply.code
        fact["msg"] = reply.data.get("msg")
    return fact


def _field(reply: Reply, name: str) -> Any:
    return reply.data.get(name) if isinstance(reply.data, dict) else None


def _stop_fact(stop: Stop) -> dict[str, Any]:
    return {
        "slot": stop.slot,
        "quantity": stop.quantity,
        "trigger": stop.trigger,
        "wire_id": stop.wire_id,
    }


# ---------------------------------------------------------------------------
# Verdicts
# ---------------------------------------------------------------------------


def judge(findings: Findings, sizing: Sizing | None) -> dict[str, dict[str, Any]]:
    """Each question's verdict and the facts it rests on."""
    out: dict[str, dict[str, Any]] = {}
    second = findings.second_stop
    if not second.get("main", {}).get("accepted") or not second.get("main_resting_before_part"):
        out["second_stop_accepted"] = _v(Verdict.INCONCLUSIVE, "the first stop never rested")
    elif second.get("part_accepted"):
        out["second_stop_accepted"] = _v(Verdict.PASS, "accepted while the first rested", second)
    elif "part" in second:
        out["second_stop_accepted"] = _v(Verdict.FAIL, "refused while the first rested", second)
    else:
        out["second_stop_accepted"] = _v(Verdict.INCONCLUSIVE, "not reached")

    rep = findings.replacement
    if not rep:
        out["replacement_place_then_cancel"] = _v(Verdict.INCONCLUSIVE, "not reached")
    elif not rep.get("replacing", {}).get("accepted"):
        out["replacement_place_then_cancel"] = _v(Verdict.FAIL, "the new stop was refused", rep)
    elif (
        rep.get("cancel_old", {}).get("accepted") and rep.get("old_gone") and rep.get("new_resting")
    ):
        out["replacement_place_then_cancel"] = _v(Verdict.PASS, "new rested, old cancelled", rep)
    elif "cancel_old" in rep:
        out["replacement_place_then_cancel"] = _v(Verdict.FAIL, "the old stop stayed", rep)
    else:
        out["replacement_place_then_cancel"] = _v(Verdict.INCONCLUSIVE, "not finished", rep)

    close = findings.close
    first = close.get("first", {})
    if not close.get("stops_resting"):
        out["reduce_only_close_accepted"] = _v(Verdict.INCONCLUSIVE, "no stop rested", close)
    elif first.get("accepted") and _dec_or_none(close.get("position_after")) == 0:
        out["reduce_only_close_accepted"] = _v(Verdict.PASS, "accepted and flat", close)
    elif "code" in first:
        out["reduce_only_close_accepted"] = _v(
            Verdict.FAIL, f"refused with code {first['code']}", close
        )
    else:
        out["reduce_only_close_accepted"] = _v(Verdict.INCONCLUSIVE, "no clear answer", close)

    ids = findings.ids
    trig = findings.triggers
    if not ids:
        out["client_ids_round_trip"] = _v(Verdict.INCONCLUSIVE, "no stop was queried")
    elif not all(fact["unchanged"] and fact["client_reads_back"] for fact in ids):
        out["client_ids_round_trip"] = _v(Verdict.FAIL, "an id came back changed", {"ids": ids})
    elif not trig.get("outcomes"):
        out["client_ids_round_trip"] = _v(
            Verdict.INCONCLUSIVE, "resting ids unchanged; no triggered stop to check", {"ids": ids}
        )
    elif not trig.get("history_has_every_id"):
        out["client_ids_round_trip"] = _v(Verdict.FAIL, "history lost an id", {"ids": ids})
    else:
        out["client_ids_round_trip"] = _v(
            Verdict.PASS, "unchanged resting, by id and in history", {"ids": ids}
        )
    # The order a stop becomes in the matching engine when it triggers: whether it
    # carries the stop's id is recorded, not judged, since the client follows it by
    # the venue's order id. A restart that finds it still open sees this id.
    wire_ids = {label: fact.get("wire_id") for label, fact in trig.get("stops", {}).items()}
    out["client_ids_round_trip"]["triggered_order_ids"] = {
        label: {
            "stop": wire_ids.get(label),
            "triggered_order": outcome["triggered_order"].get("client_order_id"),
            "same": outcome["triggered_order"].get("client_order_id") == wire_ids.get(label),
        }
        for label, outcome in trig.get("outcomes", {}).items()
        if "triggered_order" in outcome
    }

    out["triggered_stops_close_to_zero"] = _judge_triggers(trig, sizing)
    return out


# What the trigger verdict adds to its basis; dropped again when a result file is judged anew.
_TRIGGER_JUDGED_KEYS = (
    "final_position",
    "lowest_position",
    "oversize_stop_closed_to_position",
    "stop_triggered_on_flat",
    "stops_triggered_on_flat",
)


def _stop_triggered(outcome: Mapping[str, Any]) -> bool:
    return (
        outcome.get("status") in _STOP_STATUSES_TRIGGERED
        or _has_id(outcome.get("actual_order_id"))
        or _has_id(outcome.get("trigger_time"))
    )


def _stop_executed(outcome: Mapping[str, Any]) -> Decimal | None:
    """How much a triggered stop filled: what its order executed, nothing when it never
    reached the matching engine, unknown when its order could not be read."""
    if "triggered_order" in outcome:
        return _dec_or_zero(outcome["triggered_order"].get("executed_qty"))
    if not _has_id(outcome.get("actual_order_id")):
        return Decimal(0)
    return None


def _judge_triggers(trig: dict[str, Any], sizing: Sizing | None) -> dict[str, Any]:
    """The position path the fills add up to decides where the position went; the
    position read is the cross-check, and both are in the basis."""
    if not trig or sizing is None:
        return _v(Verdict.INCONCLUSIVE, "not reached")
    path = trig.get("running_position") or {}
    lowest = _dec_or_none(path.get("lowest"))
    final = _dec_or_none(path.get("final"))
    lowest_reading = _dec_or_none(trig.get("lowest_position_reading"))
    triggered = {
        label: outcome
        for label, outcome in (trig.get("outcomes") or {}).items()
        if _stop_triggered(outcome)
    }
    executed = {label: _stop_executed(outcome) for label, outcome in triggered.items()}
    known = {label: run for label, run in executed.items() if run is not None}
    # A stop for more than what was left closed only what was left.
    oversize = any(
        Decimal(0) < run < _dec(triggered[label]["quantity"]) for label, run in known.items()
    )
    # A stop that triggered after the others had closed the whole position, and
    # filled nothing: the venue refused it rather than open the other way.
    on_flat = [
        {
            "stop": label,
            "status": triggered[label].get("status"),
            "reject_reason": triggered[label].get("reject_reason"),
            "executed_qty": run,
        }
        for label, run in known.items()
        if run == 0
        and len(known) == len(executed)
        and sum((r for other, r in known.items() if other != label), Decimal(0)) == sizing.position
    ]
    basis = trig | {
        "final_position": final,
        "lowest_position": lowest,
        "oversize_stop_closed_to_position": oversize,
        "stop_triggered_on_flat": bool(on_flat),
        "stops_triggered_on_flat": on_flat,
    }
    if lowest is not None and lowest < 0:
        return _v(Verdict.FAIL, "the fills took the position below zero", basis)
    if trig.get("reversed_while_waiting") is not None or (
        lowest_reading is not None and lowest_reading < 0
    ):
        # A lagging read shows an earlier position, and none of those was below zero.
        return _v(Verdict.FAIL, "the position was read below zero", basis)
    if lowest is None or final is None:
        # Polling alone can miss a short reversal between two reads.
        return _v(Verdict.INCONCLUSIVE, "the fills from the entry on could not be read", basis)
    settlement = trig.get("settlement")
    if not settlement or not settlement.get("settled"):
        return _v(Verdict.INCONCLUSIVE, _unsettled_reason(settlement), basis)
    if len(triggered) < 2:
        return _v(Verdict.INCONCLUSIVE, f"{len(triggered)} stop(s) triggered", basis)
    if len(known) < len(executed):
        return _v(Verdict.INCONCLUSIVE, "a triggered order could not be read", basis)
    if final != 0:
        return _v(Verdict.FAIL, "stops triggered and a position was left", basis)
    if sum(known.values(), Decimal(0)) != sizing.position:
        return _v(Verdict.FAIL, "the stops filled more or less than the position", basis)
    return _v(Verdict.PASS, "closed to zero, never reversed", basis)


def _unsettled_reason(settlement: Mapping[str, Any] | None) -> str:
    if not settlement:
        return "the stops and the position were not followed until they settled"
    parts = []
    not_final = settlement.get("stops_not_final") or {}
    if not_final:
        statuses = ", ".join(f"{label}: {status}" for label, status in not_final.items())
        parts.append(f"stops not final ({statuses})")
    if not settlement.get("reading_agrees_with_fills"):
        parts.append(
            f"position read {settlement.get('position_reading')}, "
            f"fills add up to {settlement.get('position_from_fills')}"
        )
    limit = settlement.get("limit_secs")
    within = f" within {limit} seconds" if limit is not None else ""
    return f"not settled{within}: " + "; ".join(parts)


def recommend(verdicts: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """What the run supports registering for the venue it ran on."""

    def passed(name: str) -> bool:
        return verdicts.get(name, {}).get("verdict") == Verdict.PASS

    trig_basis = verdicts.get("triggered_stops_close_to_zero", {}).get("basis", {})
    place_then_cancel = all(
        passed(name)
        for name in (
            "second_stop_accepted",
            "replacement_place_then_cancel",
            "triggered_stops_close_to_zero",
            "client_ids_round_trip",
        )
    )
    return {
        "place_then_cancel": place_then_cancel,
        "oversize_stop_closes_to_position": place_then_cancel
        and bool(trig_basis.get("oversize_stop_closed_to_position")),
        "reduce_only_close_with_stops_resting": passed("reduce_only_close_accepted"),
    }


# ---------------------------------------------------------------------------
# Judging a result file anew, offline
# ---------------------------------------------------------------------------


def read_result_file(path: Path) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line, parse_float=Decimal) for line in handle if line.strip()]


def rejudge(records: list[dict[str, Any]]) -> dict[str, Any]:
    """The verdicts a result file supports, worked out again from what it holds.

    The findings come from the file's verdicts record; the trigger evidence is read
    again from the venue's answers in the file, every one of them up to the first
    order the cleanup sent, so that answers recorded after the verdict count too.
    Nothing is sent and the file is not changed.
    """
    findings, sizing = findings_from_result(records)
    findings.triggers = trigger_evidence_from_result(records, findings.triggers)
    verdicts = judge(findings, sizing)
    recorded = next((r for r in reversed(records) if r.get("kind") == "verdicts"), {})
    return {
        "verdicts": verdicts,
        "recommendation": recommend(verdicts),
        "recorded_verdicts": {
            name: v.get("verdict") for name, v in (recorded.get("verdicts") or {}).items()
        },
    }


def findings_from_result(records: list[dict[str, Any]]) -> tuple[Findings, Sizing | None]:
    sizing_record = next((r for r in records if r.get("kind") == "sizing"), None)
    sizing = (
        Sizing(
            part=_dec(sizing_record["part_quantity"]),
            position=_dec(sizing_record["position_quantity"]),
        )
        if sizing_record is not None
        else None
    )
    findings = Findings()
    recorded = next((r for r in reversed(records) if r.get("kind") == "verdicts"), None)
    if recorded is None:
        return findings, sizing
    if isinstance(recorded.get("findings"), dict):
        saved = recorded["findings"]
        findings.second_stop = dict(saved.get("second_stop") or {})
        findings.replacement = dict(saved.get("replacement") or {})
        findings.close = dict(saved.get("close") or {})
        findings.ids = list(saved.get("ids") or [])
        findings.triggers = dict(saved.get("triggers") or {})
        findings.aborted = saved.get("aborted")
        return findings, sizing
    # A file written before the findings were saved: each verdict's basis is the
    # finding it was judged from.
    verdicts = recorded.get("verdicts") or {}

    def basis(name: str) -> dict[str, Any]:
        return dict((verdicts.get(name) or {}).get("basis") or {})

    findings.second_stop = basis("second_stop_accepted")
    findings.replacement = basis("replacement_place_then_cancel")
    findings.close = basis("reduce_only_close_accepted")
    findings.ids = list(basis("client_ids_round_trip").get("ids") or [])
    triggers = basis("triggered_stops_close_to_zero")
    for key in (*_TRIGGER_JUDGED_KEYS, "lowest_position_seen"):
        triggers.pop(key, None)
    findings.triggers = triggers
    return findings, sizing


def _exchanges(records: list[dict[str, Any]]) -> list[tuple[dict[str, Any], dict[str, Any], Any]]:
    """Each answered request with its answer and the answer's parsed body."""
    pairs: list[tuple[dict[str, Any], dict[str, Any], Any]] = []
    pending: dict[str, Any] | None = None
    for record in records:
        if record.get("kind") == "request":
            pending = record
        elif record.get("kind") == "reply" and pending is not None and "body" in record:
            if (record.get("label"), record.get("attempt")) == (
                pending.get("label"),
                pending.get("attempt"),
            ):
                pairs.append((pending, record, parse_body(str(record["body"]))))
    return pairs


def trigger_evidence_from_result(
    records: list[dict[str, Any]], triggers: dict[str, Any]
) -> dict[str, Any]:
    """The trigger stage's evidence read again from the venue's answers in a result file:
    each stop's last state, its triggered order, the fills, and the position reads from
    the first stage 3 stop on, until the cleanup sent an order of its own."""
    stops = triggers.get("stops") or {}
    if not stops:
        return triggers
    label_of = {str(fact["wire_id"]): label for label, fact in stops.items()}
    states: dict[str, Mapping[str, Any] | None] = dict.fromkeys(stops)
    orders: dict[str, Mapping[str, Any]] = {}
    readings: list[Decimal] = []
    fills: Any = None
    placing, closing = False, False
    symbol = None
    for request, reply, data in _exchanges(records):
        method, path = request.get("method"), request.get("path")
        label = str(request.get("label", ""))
        if method == "POST" and path == "/fapi/v1/algoOrder" and label.startswith("stage 3"):
            placing = True
            symbol = (request.get("params") or {}).get("symbol", symbol)
        elif method == "POST" and path == "/fapi/v1/order" and placing:
            closing = True
        if method != "GET" or not 200 <= int(reply.get("status", 0)) < 300:
            continue
        rows = data if isinstance(data, list) else [data]
        if path in ("/fapi/v1/algoOrder", "/fapi/v1/allAlgoOrders"):
            for row in rows:
                if isinstance(row, dict) and "algoStatus" in row:
                    stop = label_of.get(str(row.get("clientAlgoId")))
                    if stop is not None:
                        states[stop] = row
        elif path == "/fapi/v1/order" and isinstance(data, dict) and "orderId" in data:
            orders[str(data["orderId"])] = data
        elif path == "/fapi/v1/userTrades" and isinstance(data, list):
            fills = data
        elif path == "/fapi/v2/positionRisk" and placing and not closing:
            readings.append(
                sum(
                    (
                        _dec(row["positionAmt"])
                        for row in rows
                        if isinstance(row, dict) and row.get("symbol") in (symbol, None)
                    ),
                    Decimal(0),
                )
            )
    outcomes: dict[str, dict[str, Any]] = {}
    for label, fact in stops.items():
        outcome = stop_outcome(_dec(fact["quantity"]), states[label])
        order = orders.get(str(outcome["actual_order_id"]))
        if _has_id(outcome["actual_order_id"]) and order is not None:
            outcome["triggered_order"] = triggered_order_fact(order)
        outcomes[label] = outcome
    path_ = (
        running_position(fills, triggers.get("entry_order_id"))
        if fills is not None
        else dict(triggers.get("running_position") or {})
    )
    reading = readings[-1] if readings else None
    return triggers | {
        "outcomes": outcomes,
        "running_position": path_,
        "lowest_position_reading": min(readings) if readings else None,
        "final_position_reading": reading,
        "settlement": settlement_of(states, reading, path_) | {"source": "result file"},
    }


def _v(verdict: Verdict, reason: str, basis: Any = None) -> dict[str, Any]:
    return {"verdict": verdict, "reason": reason, "basis": basis or {}}


def _dec_or_zero(value: Any) -> Decimal:
    if value in (None, ""):
        return Decimal(0)
    return _dec(value)


def _dec_or_none(value: Any) -> Decimal | None:
    return None if value in (None, "") else _dec(value)


# ---------------------------------------------------------------------------
# The simulated venue (dry runs and tests)
# ---------------------------------------------------------------------------


class SimulatedVenue:
    """A small in-process stand-in for the demo venue. Nothing it says is evidence.

    It holds one one-way position, keeps reduce-only stops, and once a stop rests
    within half a percent of the price it moves the price below every stop on the
    next price read, so the stops trigger; the first ``rises`` such reads move the
    price one percent up instead. ``refuse_reduce_only_close`` makes a reduce-only
    market order refused while stops rest (code -2022); ``refuse_id_length`` refuses
    a stop whose client id is at least that long; ``fail`` makes a request go
    unanswered. As on the demo venue, once stops trigger the next
    ``position_lag_reads`` position reads still show the position from before, and the
    next ``trigger_lag_reads`` queries of each triggered stop show it TRIGGERING.
    """

    def __init__(
        self,
        *,
        price: Decimal = Decimal("3000.00"),
        rules: SymbolRules | None = None,
        refuse_reduce_only_close: bool = False,
        refuse_id_length: int | None = None,
        rises: int = 0,
        fail: Callable[[str, str, Mapping[str, str]], bool] | None = None,
        position_lag_reads: int = 0,
        trigger_lag_reads: int = 0,
    ) -> None:
        self.rises = rises
        self.position_lag_reads = position_lag_reads
        self.trigger_lag_reads = trigger_lag_reads
        self._position_shown = Decimal(0)
        self._position_lag_left = 0
        self._status_lag: dict[str, int] = {}
        self.rules = rules or SymbolRules(
            "ETHUSDT", Decimal("0.01"), Decimal("0.001"), Decimal("0.001"), Decimal("20")
        )
        self.price = price
        self.position = Decimal(0)
        self.algos: dict[str, dict[str, Any]] = {}
        self.orders: dict[int, dict[str, Any]] = {}
        self.trades: list[dict[str, Any]] = []
        self.refuse_reduce_only_close = refuse_reduce_only_close
        self.refuse_id_length = refuse_id_length
        self.fail = fail
        self.sent: list[tuple[str, str, dict[str, str]]] = []
        self._ids = 1000
        self._clock = 1_700_000_000_000

    def send(self, method: str, path: str, params: Mapping[str, str], *, signed: bool) -> Reply:
        del signed
        params = dict(params)
        self.sent.append((method, path, params))
        self._clock += 10
        if self.fail is not None and self.fail(method, path, params):
            raise TransportFailure(f"{method} {path}: simulated")
        handler = getattr(self, f"_{method.lower()}_{path.strip('/').replace('/', '_')}", None)
        if handler is None:
            return self._reply({"code": -1000, "msg": f"unsimulated {method} {path}"}, 400)
        return handler(params)

    # helpers
    def _reply(self, data: Any, status: int = 200) -> Reply:
        body = json.dumps(data, default=str)
        return Reply(status, body, parse_body(body))

    def _next_id(self) -> int:
        self._ids += 1
        return self._ids

    def _fill(self, side: str, quantity: Decimal) -> int:
        order_id = self._next_id()
        self.position += quantity if side == "BUY" else -quantity
        self.trades.append(
            {
                "id": order_id,
                "orderId": order_id,
                "side": side,
                "qty": str(quantity),
                "price": str(self.price),
                "time": self._clock,
            }
        )
        return order_id

    def _trigger(self) -> None:
        before = self.position
        for algo in sorted(self.algos.values(), key=lambda a: -Decimal(a["triggerPrice"])):
            if algo["algoStatus"] != "NEW" or self.price > Decimal(algo["triggerPrice"]):
                continue
            self._status_lag[algo["clientAlgoId"]] = self.trigger_lag_reads
            algo["triggerTime"] = self._clock
            quantity = min(Decimal(algo["quantity"]), max(self.position, Decimal(0)))
            if quantity == 0:
                # As the demo venue does: refused, with no order in the matching engine.
                algo.update(algoStatus="REJECTED", rejectReason="Reduce only reject")
                continue
            order_id = self._fill("SELL", quantity)
            self.orders[order_id] = {
                "orderId": order_id,
                "clientOrderId": algo["clientAlgoId"],
                "status": "FILLED",
                "executedQty": str(quantity),
                "reduceOnly": True,
                "origType": "MARKET",
            }
            algo.update(algoStatus="FINISHED", actualOrderId=str(order_id))
        if self.position != before and self.position_lag_reads and not self._position_lag_left:
            self._position_shown = before
            self._position_lag_left = self.position_lag_reads

    # public market data
    def _get_fapi_v1_time(self, params: dict[str, str]) -> Reply:
        return self._reply({"serverTime": self._clock})

    def _get_fapi_v1_exchangeInfo(self, params: dict[str, str]) -> Reply:
        r = self.rules
        return self._reply(
            {
                "symbols": [
                    {
                        "symbol": r.symbol,
                        "contractType": "PERPETUAL",
                        "status": "TRADING",
                        "filters": [
                            {"filterType": "PRICE_FILTER", "tickSize": str(r.tick_size)},
                            {
                                "filterType": "LOT_SIZE",
                                "stepSize": str(r.step_size),
                                "minQty": str(r.min_qty),
                            },
                            {"filterType": "MIN_NOTIONAL", "notional": str(r.min_notional)},
                        ],
                    }
                ]
            }
        )

    def _get_fapi_v1_ticker_price(self, params: dict[str, str]) -> Reply:
        near = [Decimal(a["triggerPrice"]) for a in self.algos.values() if a["algoStatus"] == "NEW"]
        if near and max(near) >= self.price * Decimal("0.995"):
            if self.rises > 0:
                self.rises -= 1
                self.price = (self.price * Decimal("1.01")).quantize(self.rules.tick_size)
            else:
                self.price = (min(near) - self.rules.tick_size * 5).quantize(self.rules.tick_size)
        self._trigger()
        return self._reply({"symbol": self.rules.symbol, "price": str(self.price)})

    # account
    def _get_fapi_v1_positionSide_dual(self, params: dict[str, str]) -> Reply:
        return self._reply({"dualSidePosition": False})

    def _get_fapi_v2_positionRisk(self, params: dict[str, str]) -> Reply:
        shown = self.position
        if self._position_lag_left > 0:
            self._position_lag_left -= 1
            shown = self._position_shown
        return self._reply(
            [
                {
                    "symbol": self.rules.symbol,
                    "positionAmt": str(shown),
                    "positionSide": "BOTH",
                }
            ]
        )

    def _get_fapi_v1_openOrders(self, params: dict[str, str]) -> Reply:
        return self._reply([o for o in self.orders.values() if o["status"] == "NEW"])

    def _get_fapi_v1_userTrades(self, params: dict[str, str]) -> Reply:
        since = int(params.get("startTime", "0"))
        return self._reply([t for t in self.trades if t["time"] >= since])

    # orders
    def _post_fapi_v1_order(self, params: dict[str, str]) -> Reply:
        quantity = Decimal(params["quantity"])
        reduce_only = params.get("reduceOnly") == "true"
        resting = any(a["algoStatus"] == "NEW" for a in self.algos.values())
        if reduce_only and ((resting and self.refuse_reduce_only_close) or self.position == 0):
            return self._reply({"code": -2022, "msg": "ReduceOnly Order is rejected."}, 400)
        if reduce_only:
            quantity = min(quantity, abs(self.position))
        order_id = self._fill(params["side"], quantity)
        self.orders[order_id] = {
            "orderId": order_id,
            "clientOrderId": params["newClientOrderId"],
            "status": "FILLED",
            "executedQty": str(quantity),
            "reduceOnly": reduce_only,
            "origType": "MARKET",
        }
        return self._reply(self.orders[order_id] | {"status": "NEW", "executedQty": "0"})

    def _get_fapi_v1_order(self, params: dict[str, str]) -> Reply:
        if "origClientOrderId" in params:
            wanted = params["origClientOrderId"]
            found = [o for o in self.orders.values() if o["clientOrderId"] == wanted]
            order = found[0] if found else None
        else:
            order = self.orders.get(int(params["orderId"]))
        if order is None:
            return self._reply({"code": -2013, "msg": "Order does not exist."}, 400)
        return self._reply(order)

    def _delete_fapi_v1_order(self, params: dict[str, str]) -> Reply:
        order = self.orders.get(int(params["orderId"]))
        if order is None or order["status"] != "NEW":
            return self._reply({"code": -2011, "msg": "Unknown order sent."}, 400)
        order["status"] = "CANCELED"
        return self._reply(order)

    def _post_fapi_v1_algoOrder(self, params: dict[str, str]) -> Reply:
        wire = params["clientAlgoId"]
        if self.refuse_id_length is not None and len(wire) >= self.refuse_id_length:
            return self._reply({"code": -4015, "msg": "Client order id length is invalid."}, 400)
        if self.position == 0:
            return self._reply({"code": -2022, "msg": "ReduceOnly Order is rejected."}, 400)
        if Decimal(params["triggerPrice"]) >= self.price:
            return self._reply({"code": -2021, "msg": "Order would immediately trigger."}, 400)
        algo = {
            "algoId": self._next_id(),
            "clientAlgoId": wire,
            "algoType": "CONDITIONAL",
            "orderType": "STOP_MARKET",
            "symbol": params["symbol"],
            "side": params["side"],
            "quantity": params["quantity"],
            "triggerPrice": params["triggerPrice"],
            "algoStatus": "NEW",
            "reduceOnly": True,
            "actualOrderId": "",
            "triggerTime": 0,
        }
        self.algos[wire] = algo
        return self._reply(algo)

    def _get_fapi_v1_algoOrder(self, params: dict[str, str]) -> Reply:
        wire = params.get("clientAlgoId", "")
        algo = self.algos.get(wire)
        if algo is None:
            return self._reply({"code": -2013, "msg": "Order does not exist."}, 400)
        if self._status_lag.get(wire, 0) > 0:
            self._status_lag[wire] -= 1
            shown = {k: v for k, v in algo.items() if k != "rejectReason"}
            return self._reply(shown | {"algoStatus": "TRIGGERING", "actualOrderId": ""})
        return self._reply(algo)

    def _delete_fapi_v1_algoOrder(self, params: dict[str, str]) -> Reply:
        algo = self.algos.get(params.get("clientAlgoId", ""))
        if algo is None or algo["algoStatus"] != "NEW":
            return self._reply({"code": -2011, "msg": "Unknown order sent."}, 400)
        algo["algoStatus"] = "CANCELED"
        return self._reply(
            {
                "algoId": algo["algoId"],
                "clientAlgoId": algo["clientAlgoId"],
                "code": "200",
                "msg": "success",
            }
        )

    def _get_fapi_v1_openAlgoOrders(self, params: dict[str, str]) -> Reply:
        return self._reply([a for a in self.algos.values() if a["algoStatus"] == "NEW"])

    def _get_fapi_v1_allAlgoOrders(self, params: dict[str, str]) -> Reply:
        return self._reply(list(self.algos.values()))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


@dataclass
class Outcome:
    verdicts: dict[str, dict[str, Any]]
    recommendation: dict[str, Any]
    cleanup: dict[str, Any]
    aborted: str | None


def run(probe: Probe, *, offset_setter: Callable[[int], None] | None = None) -> Outcome:
    """Preflight, the stages, the verdicts and, whatever happened, the cleanup."""
    previous = signal.getsignal(signal.SIGTERM)

    def _terminate(_signum: int, _frame: object) -> None:
        raise ProbeInterrupted

    signal.signal(signal.SIGTERM, _terminate)
    try:
        try:
            probe.preflight(offset_setter)
        except (ProbeRefused, StageFailed, TransportFailure) as error:
            probe.venue.note("refused", reason=str(error))
            raise ProbeRefused(str(error)) from None
        except (KeyboardInterrupt, ProbeInterrupted):
            probe.venue.note("refused", reason="interrupted before any order was sent")
            raise ProbeRefused("interrupted before any order was sent") from None
        try:
            probe.stage_stops_and_close()
            probe.stage_triggers()
        except (StageFailed, TransportFailure, ProbeRefused) as error:
            probe.findings.aborted = f"{type(error).__name__}: {error}"
        except (KeyboardInterrupt, ProbeInterrupted):
            probe.findings.aborted = "interrupted"
        except Exception as error:  # the cleanup must run whatever went wrong
            probe.findings.aborted = f"{type(error).__name__}: {error}"
        if probe.findings.aborted:
            probe.venue.note("aborted", reason=probe.findings.aborted)
        verdicts = judge(probe.findings, probe.sizing)
        recommendation = recommend(verdicts)
        probe.venue.note(
            "verdicts",
            verdicts=verdicts,
            recommendation=recommendation,
            findings=asdict(probe.findings),
        )
    finally:
        interrupt = signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            cleanup = probe.clean_up()
        except Exception as error:  # reported, never raised past the cleanup
            cleanup = {"ok": False, "failures": [f"{type(error).__name__}: {error}"]}
        probe.venue.note("cleanup", **cleanup)
        signal.signal(signal.SIGINT, interrupt)
        signal.signal(signal.SIGTERM, previous)
    return Outcome(verdicts, recommendation, cleanup, probe.findings.aborted)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Measure how a Binance USD-M demo venue handles reduce-only stops."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--send", action="store_true", help="run the probe on the venue")
    mode.add_argument(
        "--check-only",
        action="store_true",
        help="signed reads only: the checks a run makes before its first order",
    )
    mode.add_argument(
        "--cleanup-only",
        action="store_true",
        help="cancel every order on the symbol and close its position, whoever made them",
    )
    mode.add_argument(
        "--rejudge",
        type=Path,
        metavar="RESULT_FILE",
        help="work out the verdicts of an earlier run's result file again, offline",
    )
    parser.add_argument("--i-understand-this-sends-orders", action="store_true", dest="confirmed")
    parser.add_argument("--venue", choices=sorted(VENUE_HOSTS), default="demo")
    parser.add_argument("--key-id")
    parser.add_argument("--tenant-id")
    parser.add_argument("--vault-dir", type=Path, default=Path.home() / ".arx" / "vault")
    parser.add_argument("--result-file", type=Path)
    parser.add_argument("--symbol", default="ETHUSDT")
    parser.add_argument("--part-slot", default=DEFAULT_PART_SLOT)
    parser.add_argument("--max-position-notional", type=Decimal, default=Decimal("150"))
    parser.add_argument("--trigger-gap-bps", type=Decimal, default=Decimal(5))
    parser.add_argument("--trigger-wait-secs", type=float, default=900.0)
    parser.add_argument("--settle-secs", type=float, default=60.0)
    parser.add_argument("--max-rearms", type=int, default=10)
    parser.add_argument(
        "--reference-price",
        type=Decimal,
        default=Decimal("3000.00"),
        help="dry run only: the simulated price",
    )
    return parser.parse_args(argv)


def _mode(args: argparse.Namespace) -> str | None:
    for name in ("send", "check_only", "cleanup_only"):
        if getattr(args, name):
            return name
    return None


def check_send_arguments(args: argparse.Namespace) -> None:
    """Refuse a mode that reaches the venue unless it is fully named, and confirmed when
    it can send an order."""
    mode = _mode(args)
    if mode is None:
        return
    flag = "--" + mode.replace("_", "-")
    if mode != "check_only" and not args.confirmed:
        raise ProbeRefused(f"{flag} needs --i-understand-this-sends-orders")
    base_url_for(args.venue)
    missing = [name for name in ("key_id", "tenant_id", "result_file") if not getattr(args, name)]
    if missing:
        raise ProbeRefused(f"{flag} needs {', '.join('--' + m.replace('_', '-') for m in missing)}")
    if args.result_file.exists():
        raise ProbeRefused(f"{args.result_file} exists; the result file must be new")


def settings_from(args: argparse.Namespace) -> Settings:
    validate_slot_name(args.part_slot)
    return Settings(
        symbol=args.symbol.upper(),
        part_slot=args.part_slot,
        max_position_notional=args.max_position_notional,
        trigger_gap=args.trigger_gap_bps / Decimal(10000),
        trigger_wait_secs=args.trigger_wait_secs,
        settle_secs=args.settle_secs,
        max_rearms=args.max_rearms,
    )


def _real_transport(args: argparse.Namespace) -> SignedRest:
    from custos.core.per_key_vault import PerKeyVault
    from custos.core.venue_proxy import venue_proxy_from_environment
    from custos.engines.nautilus.ledger_http import venue_opener

    base_url = base_url_for(args.venue)
    credential = PerKeyVault(
        vault_dir=args.vault_dir.expanduser(),
        tenant_id=args.tenant_id,
        initiator="binance-demo-stop-probe",
    ).decrypt(args.key_id)
    proxy = venue_proxy_from_environment(os.environ)
    print(json.dumps({"venue": base_url, "route": proxy.redacted if proxy else "direct"}))
    return SignedRest(
        base_url,
        api_key=str(credential["api_key"]),
        api_secret=str(credential["api_secret"]),
        opener=venue_opener(proxy),
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.rejudge is not None:
        return rejudge_file(args.rejudge, echo=print)
    try:
        check_send_arguments(args)
        settings = settings_from(args)
    except (ProbeRefused, ValueError) as error:
        print(json.dumps({"outcome": "refused", "reason": str(error)}))
        return 2

    mode = _mode(args)
    if mode is None:
        return dry_run(settings, reference_price=args.reference_price, echo=print)
    transport = _real_transport(args)
    journal = Journal(args.result_file)
    journal.write(
        "start", mode=mode, venue=args.venue, base_url=base_url_for(args.venue), argv=sys.argv[1:]
    )
    probe = Probe(
        Venue(transport, journal),
        settings,
        now_ms=lambda: int(time.time() * 1000),
        sleep=time.sleep,
        monotonic=time.monotonic,
    )

    def set_offset(offset_ms: int) -> None:
        transport.offset_ms = offset_ms

    try:
        if mode == "check_only":
            return check_only(probe, set_offset, echo=print)
        if mode == "cleanup_only":
            return cleanup_only(probe, set_offset, echo=print)
        return _send(probe, set_offset)
    finally:
        journal.close()


def _send(probe: Probe, set_offset: Callable[[int], None]) -> int:
    try:
        outcome = run(probe, offset_setter=set_offset)
    except ProbeRefused as error:
        print(json.dumps({"outcome": "refused", "reason": str(error)}))
        return 2
    print(json.dumps(_summary(outcome, probe, simulated=False), default=str))
    if not outcome.cleanup.get("ok"):
        return 1
    return 3 if outcome.aborted else 0


def rejudge_file(path: Path, *, echo: Callable[[str], None]) -> int:
    """Print the verdicts a result file supports, judged again; the file is only read."""
    try:
        records = read_result_file(path)
    except (OSError, json.JSONDecodeError) as error:
        echo(json.dumps({"outcome": "refused", "reason": f"{type(error).__name__}: {error}"}))
        return 2
    echo(json.dumps({"rejudged": str(path), **rejudge(records)}, default=str, indent=2))
    return 0


def check_only(
    probe: Probe, set_offset: Callable[[int], None] | None, *, echo: Callable[[str], None]
) -> int:
    """The checks a run makes before its first order, and nothing else."""
    try:
        probe.preflight(set_offset)
    except (ProbeRefused, StageFailed, TransportFailure) as error:
        probe.venue.note("refused", reason=str(error))
        echo(json.dumps({"outcome": "refused", "reason": str(error)}))
        return 2
    sizing = probe.sizing
    assert sizing is not None
    probe.venue.note("checked")
    echo(
        json.dumps(
            {
                "outcome": "checked",
                "part_quantity": sizing.part,
                "position_quantity": sizing.position,
            },
            default=str,
        )
    )
    return 0


def cleanup_only(
    probe: Probe, set_offset: Callable[[int], None] | None, *, echo: Callable[[str], None]
) -> int:
    """Clear the symbol: every order cancelled, the position closed."""
    try:
        probe.prepare(set_offset)
    except (ProbeRefused, StageFailed, TransportFailure) as error:
        probe.venue.note("refused", reason=str(error))
        echo(json.dumps({"outcome": "refused", "reason": str(error)}))
        return 2
    interrupt = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        report = probe.clean_up(everything=True)
    finally:
        signal.signal(signal.SIGINT, interrupt)
    probe.venue.note("cleanup", **report)
    echo(json.dumps({"outcome": "cleanup", **report}, default=str))
    return 0 if report.get("ok") else 1


def dry_run(settings: Settings, *, reference_price: Decimal, echo: Callable[[str], None]) -> int:
    """Print the requests a run would send, generated against the simulated venue."""
    simulated = SimulatedVenue(price=reference_price)
    clock = _DryClock()
    probe = Probe(
        Venue(simulated, Journal(None), sleep=clock.sleep),
        settings,
        now_ms=clock.now_ms,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    echo(
        json.dumps(
            {
                "dry_run": True,
                "note": (
                    "requests below are generated against a simulated venue; the real sequence "
                    "branches on the venue's answers. Nothing is sent and nothing below is evidence."
                ),
            }
        )
    )
    try:
        outcome = run(probe)
    except ProbeRefused as error:
        echo(json.dumps({"outcome": "refused", "reason": str(error)}))
        return 2
    finally:
        for method, path, params in simulated.sent:
            echo(json.dumps({"would_send": method, "path": path, "params": params}))
    echo(json.dumps(_summary(outcome, probe, simulated=True), default=str))
    return 0 if outcome.cleanup.get("ok") and not outcome.aborted else 1


def _summary(outcome: Outcome, probe: Probe, *, simulated: bool) -> dict[str, Any]:
    key = "simulated_verdicts" if simulated else "verdicts"
    return {
        key: {name: v["verdict"] for name, v in outcome.verdicts.items()},
        "recommendation": outcome.recommendation,
        "part_id_at_36_characters_refused": bool(
            probe.findings.second_stop.get("part_id_at_maximum_refused")
        ),
        "cleanup_ok": outcome.cleanup.get("ok"),
        "aborted": outcome.aborted,
    }


class _DryClock:
    """Time that only moves when the probe sleeps, so a dry run finishes at once."""

    def __init__(self) -> None:
        self._now = 1_700_000_000.0

    def now_ms(self) -> int:
        return int(self._now * 1000)

    def sleep(self, secs: float) -> None:
        self._now += secs

    def monotonic(self) -> float:
        return self._now


if __name__ == "__main__":
    raise SystemExit(main())
