"""Read one Binance account: how it stands, what it is working, and what became of an order.

Every read here is a GET. The takeover comparison and the order probe share it, so that
the two can never disagree about how a Binance answer is to be read. A method that is
missing for a new use belongs here, not in a second reader.

All methods block; call them off the event loop. None repeats a request. What can go wrong
is kept apart by type, all of it a ``BinanceRestError`` or ``AccountReadingUnsettled``:
Binance refused, no answer came in time, the request failed, or the answer is not in the
documented shape. Only ``None`` from a lookup means that Binance itself says there is no
such order. What Demo does not serve is ``BinanceNotOffered``, never an empty value.

The shapes follow Binance's public documentation. They have not yet been checked against
real answers from Demo or live.
"""

from __future__ import annotations

import csv
import io
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, DecimalException, Inexact, InvalidOperation, localcontext
from typing import Any, Generic, Protocol, TypeVar

from custos.core.opening_inventory_contract import BINANCE_ACCOUNT_UID_MAX
from custos.engines.nautilus.binance_answers import order_not_found
from custos.engines.nautilus.binance_income_window import (
    ECONOMIC_KINDS,
    LATE_POST_MS,
    SUPPORTED_INCOME_AGE,
    TRANSFER,
    income_row,
    read_income,
)
from custos.engines.nautilus.binance_key_restrictions import (
    API_RESTRICTIONS_PATH,
    judge_key_restrictions,
)
from custos.engines.nautilus.binance_rest import (
    BinanceNotOffered,
    BinanceRefused,
    BinanceTimeout,
    BinanceUnavailable,
    RestAnswer,
)
from custos.engines.nautilus.binance_takeover import (
    OrderOutcome,
    Side,
    SymbolSettings,
    VenueAccount,
    VenueFill,
    VenueOpenOrder,
    VenuePosition,
    VenueStop,
    VenueTrade,
)
from custos.engines.nautilus.ledger_http import VenueLedgerError

_PAGE = 1000
# Binance refuses a history query over a span of seven days or more.
_WINDOW_MS = 7 * 24 * 60 * 60 * 1000 - 1

_RESTING = frozenset({"NEW", "PARTIALLY_FILLED"})
_OVER = frozenset({"FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH"})
_ALGO_WAITING = frozenset({"NEW"})
_ALGO_TRIGGERED = frozenset({"TRIGGERING", "TRIGGERED", "FINISHED"})
_ALGO_OVER = frozenset({"CANCELED", "EXPIRED", "REJECTED"})
_SIDES: dict[str, Side] = {"BUY": "buy", "SELL": "sell"}

Row = Mapping[str, Any]
T = TypeVar("T")


class AccountReadingUnsettled(RuntimeError):
    """Two answers of the venue do not fit together yet; read again."""


class ReadOnlyBinance(Protocol):
    """``BinanceRestClient.reads()``."""

    @property
    def trading_mode(self) -> str: ...
    def get(
        self,
        path: str,
        parameters: Mapping[str, Any],
        *,
        signed: bool = ...,
        within_secs: float | None = ...,
    ) -> RestAnswer: ...


@dataclass(frozen=True, slots=True)
class Reading(Generic[T]):
    """A value and when it held. One that took several requests held between the two times."""

    value: T
    # Binance's own time on the first answer, to the second; None if it wrote none.
    venue_time_ms: int | None
    # This host's clock when the last answer had arrived.
    read_at_ms: int
    # The request weight this address had used this minute, as last answered.
    used_weight: int | None


@dataclass(frozen=True, slots=True)
class VenueClock:
    server_ms: int
    # Binance's clock less this host's, taken at the middle of the request.
    ahead_ms: int
    # The true difference is within this much of ``ahead_ms``.
    uncertain_ms: int


@dataclass(frozen=True, slots=True)
class VenueOrder:
    symbol: str
    client_order_id: str
    order_id: int
    status: str
    side: Side
    position_side: str
    order_type: str
    time_in_force: str
    reduce_only: bool
    price: Decimal
    quantity: Decimal
    filled: Decimal
    average_price: Decimal
    created_ms: int
    updated_ms: int

    @property
    def resting(self) -> bool:
        return self.status in _RESTING


@dataclass(frozen=True, slots=True)
class VenueConditionalOrder:
    symbol: str
    client_order_id: str
    algo_id: int
    status: str
    side: Side
    position_side: str
    order_type: str
    reduce_only: bool
    close_position: bool
    trigger_price: Decimal
    price: Decimal
    quantity: Decimal
    # The ordinary order it became, once it has gone off and that order has a number.
    placed_order_id: int | None
    created_ms: int
    updated_ms: int


@dataclass(frozen=True, slots=True)
class WorkingOrders:
    ordinary: tuple[VenueOrder, ...]
    conditional: tuple[VenueConditionalOrder, ...]


@dataclass(frozen=True, slots=True)
class SymbolPosition:
    """The position of one symbol: one entry a side, none while it is flat."""

    settings: SymbolSettings
    sides: tuple[VenuePosition, ...]


@dataclass(frozen=True, slots=True)
class SymbolRules:
    symbol: str
    status: str
    tick_size: Decimal
    lowest_price: Decimal
    highest_price: Decimal
    quantity_step: Decimal
    smallest_quantity: Decimal
    largest_quantity: Decimal
    market_quantity_step: Decimal
    smallest_market_quantity: Decimal
    largest_market_quantity: Decimal
    smallest_notional: Decimal
    # A buy may be priced up to the mark price times the first, a sell down to it times
    # the second.
    buy_price_multiplier: Decimal
    sell_price_multiplier: Decimal


@dataclass(frozen=True, slots=True)
class BestPrices:
    bid: Decimal
    bid_quantity: Decimal
    ask: Decimal
    ask_quantity: Decimal
    time_ms: int


@dataclass(frozen=True, slots=True)
class KeyPermissions:
    can_trade_futures: bool
    can_trade_spot: bool
    can_withdraw: bool
    ip_restricted: bool
    # Why a live start would refuse this key, by field; empty for a key it accepts.
    refused_for: tuple[str, ...]


class _Requests:
    """The requests of one reading, and the times that go with them."""

    def __init__(
        self,
        reads: ReadOnlyBinance,
        whole_secs: float | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._reads = reads
        self._monotonic = monotonic
        self._ends = None if whole_secs is None else monotonic() + whole_secs
        self.answers: list[RestAnswer] = []

    def ask(self, path: str, parameters: Row, *, signed: bool = True) -> Any:
        if self._ends is None:
            answer = self._reads.get(path, parameters, signed=signed)
        else:
            left = self._ends - self._monotonic()
            if left <= 0:
                raise BinanceTimeout("the reading ran out of time", may_have_arrived=False)
            answer = self._reads.get(path, parameters, signed=signed, within_secs=left)
        self.answers.append(answer)
        return answer.payload

    def ask_for_order(self, path: str, parameters: Row, what: str) -> Row | None:
        try:
            result = _row(self.ask(path, parameters), what)
            if "code" in result:
                raise _unusable("Binance returned an error with an order")
            return result
        except BinanceRefused as refusal:
            if order_not_found(refusal.status, refusal.code):
                self.answers.append(refusal.answer)
                return None
            raise

    def reading(self, value: T) -> Reading[T]:
        first, last = self.answers[0], self.answers[-1]
        return Reading(value, first.venue_time_ms, last.read_at_ms, last.used_weight)


def _unusable(message: str) -> BinanceUnavailable:
    return BinanceUnavailable(message, may_have_arrived=False)


def _row(value: object, what: str) -> Row:
    if not isinstance(value, Mapping):
        raise _unusable(f"Binance {what} response is not an object")
    return value


def _rows(value: object, what: str) -> list[Row]:
    if not isinstance(value, list) or any(not isinstance(row, Mapping) for row in value):
        raise _unusable(f"Binance {what} response is not a list of rows")
    return value


def _text(row: Row, field: str) -> str:
    value = row.get(field)
    if not isinstance(value, str) or not value:
        raise _unusable(f"Binance row has no {field}")
    return value


def _amount(row: Row, field: str) -> Decimal:
    # Binance writes amounts as strings. A JSON number was already rounded on the way in.
    text = _text(row, field)
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise _unusable(f"Binance {field} is not a decimal") from exc
    if not value.is_finite():
        raise _unusable(f"Binance {field} is not finite")
    return value


def _positive(row: Row, field: str) -> Decimal:
    value = _amount(row, field)
    if value <= 0:
        raise _unusable(f"Binance {field} is not positive")
    return value


def _integer(row: Row, field: str) -> int:
    value = row.get(field)
    if type(value) is not int or value < 0:
        raise _unusable(f"Binance row has no exact {field}")
    return value


def _flag(row: Row, field: str) -> bool:
    value = row.get(field)
    if type(value) is not bool:
        raise _unusable(f"Binance answer has no {field}")
    return value


def _same(row: Row, field: str, expected: object) -> None:
    if row.get(field) != expected:
        raise _unusable(f"Binance answered about another {field}")


def _side(row: Row) -> Side:
    side = _SIDES.get(_text(row, "side"))
    if side is None:
        raise _unusable("Binance side is unknown")
    return side


def _status(row: Row, field: str, known: frozenset[str]) -> str:
    status = _text(row, field)
    if status not in known:
        raise _unusable(f"Binance order status {status!r} is unknown")
    return status


def _placed(row: Row) -> int | None:
    placed = row.get("actualOrderId")
    if placed in (None, "", "0"):
        return None
    if not isinstance(placed, str) or not placed.isascii() or not placed.isdecimal():
        raise _unusable("Binance conditional order has no exact actualOrderId")
    return int(placed)


def _order(row: Row, symbol: str) -> VenueOrder:
    _same(row, "symbol", symbol)
    return VenueOrder(
        symbol=symbol,
        client_order_id=_text(row, "clientOrderId"),
        order_id=_integer(row, "orderId"),
        status=_status(row, "status", _RESTING | _OVER),
        side=_side(row),
        position_side=_text(row, "positionSide"),
        order_type=_text(row, "type"),
        time_in_force=_text(row, "timeInForce"),
        reduce_only=_flag(row, "reduceOnly"),
        price=_amount(row, "price"),
        quantity=_amount(row, "origQty"),
        filled=_amount(row, "executedQty"),
        average_price=_amount(row, "avgPrice"),
        created_ms=_integer(row, "time"),
        updated_ms=_integer(row, "updateTime"),
    )


def _conditional(row: Row, symbol: str) -> VenueConditionalOrder:
    _same(row, "symbol", symbol)
    return VenueConditionalOrder(
        symbol=symbol,
        client_order_id=_text(row, "clientAlgoId"),
        algo_id=_integer(row, "algoId"),
        status=_status(row, "algoStatus", _ALGO_WAITING | _ALGO_TRIGGERED | _ALGO_OVER),
        side=_side(row),
        position_side=_text(row, "positionSide"),
        order_type=_text(row, "orderType"),
        reduce_only=_flag(row, "reduceOnly"),
        close_position=_flag(row, "closePosition"),
        trigger_price=_amount(row, "triggerPrice"),
        price=_amount(row, "price"),
        quantity=_amount(row, "quantity"),
        placed_order_id=_placed(row),
        created_ms=_integer(row, "createTime"),
        updated_ms=_integer(row, "updateTime"),
    )


def _held(rows: Iterable[Row]) -> tuple[VenuePosition, ...]:
    positions = [
        VenuePosition(_text(row, "symbol"), _text(row, "positionSide"), _amount(row, "positionAmt"))
        for row in rows
    ]
    return tuple(
        sorted(
            (row for row in positions if row.quantity != 0),
            key=lambda row: (row.symbol, row.position_side),
        )
    )


def _working_stop(row: Row, *, conditional: bool) -> VenueStop | None:
    """Do not count a target, a triggered order or an unproven quantity as cover."""
    try:
        with localcontext() as context:
            context.traps[Inexact] = True
            return _stop_terms(row, conditional=conditional)
    except (BinanceUnavailable, DecimalException):
        # Keep the identity for reconciliation in reduce-only. Unclear stop
        # terms cannot count towards the coverage needed to resume.
        return None


def _stop_terms(row: Row, *, conditional: bool) -> VenueStop | None:
    kind = row.get("orderType" if conditional else "type")
    if kind not in ("STOP", "STOP_MARKET", "TRAILING_STOP_MARKET"):
        return None
    if row.get("positionSide") != "BOTH":
        return None
    if conditional:
        if row.get("algoStatus") != "NEW" or _placed(row) is not None:
            return None
    elif row.get("status") not in ("NEW", "PARTIALLY_FILLED"):
        return None
    close_all = row.get("closePosition") is True
    remaining = None
    if not close_all:
        remaining = _positive(row, "quantity" if conditional else "origQty")
        if not conditional:
            filled = _amount(row, "executedQty")
            if filled < 0 or filled >= remaining:
                return None
            remaining -= filled
    trigger = (
        None
        if kind == "TRAILING_STOP_MARKET"
        else _positive(row, "triggerPrice" if conditional else "stopPrice")
    )
    return VenueStop(
        order_id=_integer(row, "algoId" if conditional else "orderId"),
        side=_side(row),
        order_type="STOP_LIMIT" if kind == "STOP" else str(kind),
        reduce_only=close_all or _flag(row, "reduceOnly"),
        remaining=remaining,
        trigger=trigger,
    )


def _working_ids(requests: _Requests) -> tuple[VenueOpenOrder, ...]:
    # Asked without a symbol, both answer for the whole account and have no pages.
    found = [
        VenueOpenOrder(
            _text(row, "clientOrderId"),
            _text(row, "symbol"),
            False,
            _working_stop(row, conditional=False),
        )
        for row in _rows(requests.ask("/fapi/v1/openOrders", {}), "open orders")
    ] + [
        VenueOpenOrder(
            _text(row, "clientAlgoId"),
            _text(row, "symbol"),
            True,
            _working_stop(row, conditional=True),
        )
        for row in _rows(requests.ask("/fapi/v1/openAlgoOrders", {}), "open conditional orders")
    ]
    return tuple(sorted(found, key=lambda row: (row.symbol, row.venue_id, row.conditional)))


def _settings(requests: _Requests, symbol: str) -> SymbolSettings:
    rows = _rows(requests.ask("/fapi/v1/symbolConfig", {"symbol": symbol}), "symbol configuration")
    if len(rows) != 1:
        raise _unusable("Binance answered no single symbol configuration")
    _same(rows[0], "symbol", symbol)
    return SymbolSettings(symbol, _text(rows[0], "marginType"), _integer(rows[0], "leverage"))


def _history(
    requests: _Requests, path: str, parameters: Row, from_ms: int, to_ms: int, *key: str
) -> list[Row]:
    """Every row between two moments, both included.

    The span is asked for in full: without one Binance answers the last seven days only,
    and says nothing of what it left out. A full page may have left rows out too, so its
    span is asked for again in two halves.
    """
    if from_ms > to_ms:
        raise ValueError("the span ends before it starts")
    found: dict[tuple[int, ...], Row] = {}
    spans = [
        (start, min(to_ms, start + _WINDOW_MS))
        for start in range(from_ms, to_ms + 1, _WINDOW_MS + 1)
    ]
    while spans:
        start, end = spans.pop()
        rows = _rows(
            requests.ask(path, {**parameters, "startTime": start, "endTime": end, "limit": _PAGE}),
            "history",
        )
        if len(rows) >= _PAGE:
            if start == end:
                raise _unusable("one millisecond has more rows than a page holds")
            middle = (start + end) // 2
            spans += [(start, middle), (middle + 1, end)]
            continue
        for row in rows:
            number = tuple(_integer(row, field) for field in key)
            if number in found:
                raise _unusable(f"Binance repeated a {key[0]}")
            found[number] = row
    return [found[number] for number in sorted(found)]


def _fills(
    requests: _Requests, symbol: str, order_id: int | None, from_ms: int, to_ms: int
) -> tuple[VenueFill, ...]:
    fills = []
    asked = {"symbol": symbol} if order_id is None else {"symbol": symbol, "orderId": order_id}
    # Two orders of one account that met each other share a trade number.
    for row in _history(requests, "/fapi/v1/userTrades", asked, from_ms, to_ms, "id", "orderId"):
        _same(row, "symbol", symbol)
        if order_id is not None:
            _same(row, "orderId", order_id)
        fills.append(
            VenueFill(
                trade_id=_integer(row, "id"),
                order_id=_integer(row, "orderId"),
                side=_side(row),
                price=_positive(row, "price"),
                quantity=_positive(row, "qty"),
                fee=_amount(row, "commission"),
                fee_asset=_text(row, "commissionAsset"),
                realized_pnl=_amount(row, "realizedPnl"),
                maker=_flag(row, "maker"),
                time_ms=_integer(row, "time"),
            )
        )
    return tuple(fills)


def _filter(rows: Sequence[Row], name: str) -> Row:
    found = [row for row in rows if row.get("filterType") == name]
    if len(found) != 1:
        raise _unusable(f"Binance symbol has no single {name} filter")
    return found[0]


def _find(requests: _Requests, symbol: str, client_order_id: str) -> VenueOrder | None:
    row = requests.ask_for_order(
        "/fapi/v1/order", {"symbol": symbol, "origClientOrderId": client_order_id}, "order"
    )
    if row is None:
        return None
    _same(row, "clientOrderId", client_order_id)
    return _order(row, symbol)


def _find_conditional(
    requests: _Requests, symbol: str, client_order_id: str
) -> VenueConditionalOrder | None:
    row = requests.ask_for_order(
        "/fapi/v1/algoOrder", {"clientAlgoId": client_order_id}, "conditional order"
    )
    if row is None:
        return None
    _same(row, "clientAlgoId", client_order_id)
    return _conditional(row, symbol)


def _outcome(requests: _Requests, order: VenueOrder) -> OrderOutcome:
    fills: tuple[VenueFill, ...] = ()
    if order.filled != 0:
        fills = _fills(requests, order.symbol, order.order_id, order.created_ms, order.updated_ms)
        if sum((fill.quantity for fill in fills), Decimal(0)) != order.filled:
            raise AccountReadingUnsettled("the trades of an order do not add up to its fill")
    return OrderOutcome(
        "resting" if order.resting else "over",
        order.filled,
        tuple(VenueTrade(str(fill.trade_id), fill.side, fill.quantity, fill) for fill in fills),
        order_type=order.order_type,
        quantity=order.quantity,
    )


@dataclass(frozen=True, slots=True, repr=False)
class RecoveryStatement:
    trading_mode: str
    account_uid: int
    from_ms: int
    through_ms: int
    statement: str


class BinanceAccountReader:
    """The account behind one key, on Demo or live alike.

    One reading can take several requests, a long span of history many. ``whole_secs`` bounds
    the whole of it; without it each request has only the client's own limits.
    """

    def __init__(
        self,
        reads: ReadOnlyBinance,
        *,
        whole_secs: float | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if whole_secs is not None and whole_secs <= 0:
            raise ValueError("the time for a reading must be positive")
        self._reads = reads
        self._whole_secs = whole_secs
        self._monotonic = monotonic

    def _read(self, compose: Callable[[_Requests], T]) -> Reading[T]:
        requests = _Requests(self._reads, self._whole_secs, self._monotonic)
        return requests.reading(compose(requests))

    # ---- the venue ------------------------------------------------------------------

    def clock(self) -> Reading[VenueClock]:
        def compose(requests: _Requests) -> VenueClock:
            row = _row(requests.ask("/fapi/v1/time", {}, signed=False), "time")
            server = _integer(row, "serverTime")
            sent, read = requests.answers[0].sent_at_ms, requests.answers[0].read_at_ms
            return VenueClock(server, server - (sent + read) // 2, (read - sent + 1) // 2)

        return self._read(compose)

    @staticmethod
    def _market(requests: _Requests, symbol: str) -> Row:
        answer = _row(requests.ask("/fapi/v1/exchangeInfo", {}, signed=False), "rules")
        found = [
            row for row in _rows(answer.get("symbols"), "symbols") if row.get("symbol") == symbol
        ]
        if len(found) != 1:
            raise _unusable("Binance lists no single symbol of that name")
        return found[0]

    def perpetual_minimum_notional(self, symbol: str) -> Reading[Decimal]:
        """The minimum for an active USDT perpetual. A spot or dated market cannot qualify."""

        def compose(requests: _Requests) -> Decimal:
            market = self._market(requests, symbol)
            for field, expected in (
                ("status", "TRADING"),
                ("contractType", "PERPETUAL"),
                ("quoteAsset", "USDT"),
                ("marginAsset", "USDT"),
            ):
                _same(market, field, expected)
            filters = _rows(market.get("filters"), "filters")
            return _positive(_filter(filters, "MIN_NOTIONAL"), "notional")

        return self._read(compose)

    def symbol_rules(self, symbol: str) -> Reading[SymbolRules]:
        def compose(requests: _Requests) -> SymbolRules:
            market_info = self._market(requests, symbol)
            filters = _rows(market_info.get("filters"), "filters")
            price, lot = _filter(filters, "PRICE_FILTER"), _filter(filters, "LOT_SIZE")
            market = _filter(filters, "MARKET_LOT_SIZE")
            bounds = _filter(filters, "PERCENT_PRICE")
            return SymbolRules(
                symbol=symbol,
                status=_text(market_info, "status"),
                tick_size=_positive(price, "tickSize"),
                lowest_price=_amount(price, "minPrice"),
                highest_price=_positive(price, "maxPrice"),
                quantity_step=_positive(lot, "stepSize"),
                smallest_quantity=_positive(lot, "minQty"),
                largest_quantity=_positive(lot, "maxQty"),
                market_quantity_step=_positive(market, "stepSize"),
                smallest_market_quantity=_positive(market, "minQty"),
                largest_market_quantity=_positive(market, "maxQty"),
                smallest_notional=_positive(_filter(filters, "MIN_NOTIONAL"), "notional"),
                buy_price_multiplier=_positive(bounds, "multiplierUp"),
                sell_price_multiplier=_positive(bounds, "multiplierDown"),
            )

        return self._read(compose)

    def best_prices(self, symbol: str) -> Reading[BestPrices]:
        def compose(requests: _Requests) -> BestPrices:
            row = _row(
                requests.ask("/fapi/v1/ticker/bookTicker", {"symbol": symbol}, signed=False),
                "best price",
            )
            _same(row, "symbol", symbol)
            # An empty side is written as zero, which is no price.
            return BestPrices(
                _positive(row, "bidPrice"),
                _positive(row, "bidQty"),
                _positive(row, "askPrice"),
                _positive(row, "askQty"),
                _integer(row, "time"),
            )

        return self._read(compose)

    def mark_price(self, symbol: str) -> Reading[Decimal]:
        def compose(requests: _Requests) -> Decimal:
            row = _row(
                requests.ask("/fapi/v1/premiumIndex", {"symbol": symbol}, signed=False),
                "mark price",
            )
            _same(row, "symbol", symbol)
            return _positive(row, "markPrice")

        return self._read(compose)

    # ---- the account ----------------------------------------------------------------

    def _account_uid(self, requests: _Requests) -> int:
        row = _row(requests.ask("/api/v3/account", {"omitZeroBalances": "true"}), "account")
        if "code" in row:
            raise _unusable("Binance answered an account request with an error")
        uid = row.get("uid")
        if uid is None and self._reads.trading_mode == "testnet":
            raise BinanceNotOffered("Demo does not name the account's UID")
        if type(uid) is not int or not 1 <= uid <= BINANCE_ACCOUNT_UID_MAX:
            raise _unusable("Binance answered no usable account UID")
        return uid

    def account_uid(self) -> Reading[int]:
        """The spot identity of the same key used for every futures read."""
        return self._read(self._account_uid)

    def recovery_statement(
        self, *, trading_mode: str, account_uid: int, from_ms: int, through_ms: int
    ) -> Reading[RecoveryStatement]:
        """Read one complete income window for one review. Never reuse a previous reading."""
        if (
            trading_mode not in {"testnet", "live"}
            or self._reads.trading_mode != trading_mode
            or type(account_uid) is not int
            or not 1 <= account_uid <= BINANCE_ACCOUNT_UID_MAX
            or type(from_ms) is not int
            or type(through_ms) is not int
            or not 0 <= from_ms < through_ms
        ):
            raise _unusable("Invalid capital recovery scope")

        def collect(requests: _Requests) -> RecoveryStatement:
            if self._account_uid(requests) != account_uid:
                raise _unusable("Capital recovery account mismatch")
            server = _integer(
                _row(requests.ask("/fapi/v1/time", {}, signed=False), "time"), "serverTime"
            )
            if (
                server - from_ms > int(SUPPORTED_INCOME_AGE.total_seconds()) * 1000
                or through_ms > server - LATE_POST_MS
            ):
                raise AccountReadingUnsettled("Capital recovery window is not covered")

            def page(query: Mapping[str, int]) -> list[Row]:
                return _rows(requests.ask("/fapi/v1/income", query), "income")

            # This is the internal settlement wire. No files or account identifiers
            # from the operator, and no venue comments or credentials in the payload.
            stream = io.StringIO(newline="")
            writer = csv.writer(stream, lineterminator="\n")
            writer.writerow(
                ("time", "incomeType", "income", "asset", "symbol", "tranId", "tradeId")
            )
            cursor = from_ms
            seen: set[tuple[str, int]] = set()
            size = len(stream.getvalue().encode())
            try:
                while cursor <= through_ms:
                    end = min(cursor + _WINDOW_MS, through_ms)
                    for raw in read_income(page, cursor, end):
                        row = income_row(raw)
                        if row.key in seen or row.kind not in ECONOMIC_KINDS | {TRANSFER}:
                            raise _unusable("Ambiguous or unsupported capital recovery booking")
                        seen.add(row.key)
                        trade = raw.get("tradeId")
                        if trade is None:
                            trade = ""
                        if (
                            type(trade) not in (str, int)
                            or len(str(trade)) > 20
                            or (
                                trade != ""
                                and not (str(trade).isascii() and str(trade).isdecimal())
                            )
                        ):
                            raise _unusable("Invalid capital recovery trade reference")
                        start = stream.tell()
                        writer.writerow(
                            (
                                row.occurred_ms,
                                row.kind,
                                format(row.amount, "f"),
                                row.currency,
                                row.symbol,
                                row.tran_id,
                                trade,
                            )
                        )
                        stream.seek(start)
                        size += len(stream.read().encode())
                        if size > 8 * 1024 * 1024:
                            raise _unusable("Capital recovery statement is too large")
                    cursor = end + 1
            except VenueLedgerError as exc:
                raise _unusable("Capital recovery income is incomplete") from exc
            if not seen:
                raise AccountReadingUnsettled("Empty income is not proof of coverage")
            if self._account_uid(requests) != account_uid:
                raise _unusable("Capital recovery account changed during the read")
            return RecoveryStatement(
                trading_mode, account_uid, from_ms, through_ms, stream.getvalue()
            )

        return self._read(collect)

    def key_permissions(self) -> Reading[KeyPermissions]:
        """What the key may do. Live only: Demo does not serve it."""

        def compose(requests: _Requests) -> KeyPermissions:
            row = _row(requests.ask(API_RESTRICTIONS_PATH, {}), "key restrictions")
            return KeyPermissions(
                can_trade_futures=_flag(row, "enableFutures"),
                can_trade_spot=_flag(row, "enableSpotAndMarginTrading"),
                can_withdraw=_flag(row, "enableWithdrawals"),
                ip_restricted=_flag(row, "ipRestrict"),
                refused_for=tuple(
                    violation.code.value for violation in judge_key_restrictions(row).violations
                ),
            )

        return self._read(compose)

    def account(self, symbols: Sequence[str]) -> Reading[VenueAccount]:
        """The whole account, and the margin settings of ``symbols``.

        Several requests make up one reading, so the account can move between them. Read it
        twice and compare before relying on it.
        """

        def compose(requests: _Requests) -> VenueAccount:
            account = _row(requests.ask("/fapi/v3/account", {}), "account")
            config = _row(requests.ask("/fapi/v1/accountConfig", {}), "configuration")
            return VenueAccount(
                assets=tuple(
                    sorted(
                        (_text(row, "asset"), _amount(row, "walletBalance"))
                        for row in _rows(account.get("assets"), "assets")
                    )
                ),
                positions=_held(_rows(account.get("positions"), "positions")),
                open_orders=_working_ids(requests),
                settings=tuple(_settings(requests, symbol) for symbol in sorted(set(symbols))),
                multi_assets_margin=_flag(config, "multiAssetsMargin"),
                dual_side_position=_flag(config, "dualSidePosition"),
            )

        return self._read(compose)

    def available_balance(self, asset: str = "USDT") -> Reading[Decimal]:
        """What the futures wallet has free of one asset for a new order."""

        def compose(requests: _Requests) -> Decimal:
            account = _row(requests.ask("/fapi/v3/account", {}), "account")
            found = [
                row
                for row in _rows(account.get("assets"), "assets")
                if _text(row, "asset") == asset
            ]
            if len(found) != 1:
                raise _unusable(f"Binance lists no single {asset} balance")
            return _amount(found[0], "availableBalance")

        return self._read(compose)

    def position(self, symbol: str) -> Reading[SymbolPosition]:
        def compose(requests: _Requests) -> SymbolPosition:
            rows = _rows(requests.ask("/fapi/v3/positionRisk", {"symbol": symbol}), "position")
            for row in rows:
                _same(row, "symbol", symbol)
            return SymbolPosition(_settings(requests, symbol), _held(rows))

        return self._read(compose)

    # ---- orders ---------------------------------------------------------------------

    def working_orders(self, symbol: str) -> Reading[WorkingOrders]:
        """The orders waiting on one symbol; Binance lists conditional ones apart."""

        def compose(requests: _Requests) -> WorkingOrders:
            asked = {"symbol": symbol}
            return WorkingOrders(
                tuple(
                    _order(row, symbol)
                    for row in _rows(requests.ask("/fapi/v1/openOrders", asked), "open orders")
                ),
                tuple(
                    _conditional(row, symbol)
                    for row in _rows(
                        requests.ask("/fapi/v1/openAlgoOrders", asked), "open conditional orders"
                    )
                ),
            )

        return self._read(compose)

    def orders_between(
        self, symbol: str, from_ms: int, to_ms: int
    ) -> Reading[tuple[VenueOrder, ...]]:
        """Every ordinary order of the symbol in a span, whatever became of it.

        Both ends are milliseconds and included. The span may be of any length: Binance
        answers for less than seven days at a time, so a longer one takes more requests.
        Binance forgets a cancelled or expired order without a fill after three days, and
        any order after ninety.
        """
        return self._read(
            lambda requests: tuple(
                _order(row, symbol)
                for row in _history(
                    requests, "/fapi/v1/allOrders", {"symbol": symbol}, from_ms, to_ms, "orderId"
                )
            )
        )

    def conditional_orders_between(
        self, symbol: str, from_ms: int, to_ms: int
    ) -> Reading[tuple[VenueConditionalOrder, ...]]:
        return self._read(
            lambda requests: tuple(
                _conditional(row, symbol)
                for row in _history(
                    requests, "/fapi/v1/allAlgoOrders", {"symbol": symbol}, from_ms, to_ms, "algoId"
                )
            )
        )

    def order(self, symbol: str, client_order_id: str) -> Reading[VenueOrder | None]:
        """One ordinary order by the id it was placed under; None if Binance has none.

        None says nothing of a request that is still on its way: after an order whose
        sending got no answer, ask again before treating it as never placed. It also covers
        an order Binance no longer keeps, see ``orders_between``, and a conditional one,
        which only ``conditional_order`` finds.
        """

        return self._read(lambda requests: _find(requests, symbol, client_order_id))

    def conditional_order(
        self, symbol: str, client_order_id: str
    ) -> Reading[VenueConditionalOrder | None]:
        """One conditional order by the id it was placed under; None as for ``order``."""

        return self._read(lambda requests: _find_conditional(requests, symbol, client_order_id))

    def order_fills(
        self, symbol: str, order_id: int, *, from_ms: int, to_ms: int
    ) -> Reading[tuple[VenueFill, ...]]:
        """The fills of one order between two moments, both included."""
        return self._read(lambda requests: _fills(requests, symbol, order_id, from_ms, to_ms))

    def fills_between(
        self, symbol: str, from_ms: int, to_ms: int
    ) -> Reading[tuple[VenueFill, ...]]:
        """Every fill of the symbol between two moments, both included, whosever order it was.

        For an order whose sending got no answer, so that no order number is known. Binance
        names the order's number on a fill, not the id it was placed under. It keeps fills
        for three months.
        """
        return self._read(lambda requests: _fills(requests, symbol, None, from_ms, to_ms))

    # ---- orders, as the takeover compares them ----------------------------------------

    def order_outcome(self, symbol: str, client_order_id: str) -> Reading[OrderOutcome]:
        """What became of an ordinary order, with its fills; ``unknown`` where ``order`` is None."""

        def compose(requests: _Requests) -> OrderOutcome:
            order = _find(requests, symbol, client_order_id)
            return OrderOutcome("unknown") if order is None else _outcome(requests, order)

        return self._read(compose)

    def conditional_order_outcome(self, symbol: str, client_order_id: str) -> Reading[OrderOutcome]:
        """What became of a conditional order, with the fills of the order it triggered."""

        def compose(requests: _Requests) -> OrderOutcome:
            order = _find_conditional(requests, symbol, client_order_id)
            if order is None:
                return OrderOutcome("unknown")
            if order.placed_order_id is None:
                if order.status in _ALGO_WAITING:
                    return OrderOutcome("resting")
                if order.status in _ALGO_OVER:
                    return OrderOutcome("over")
                # It went off, and the order it became has no number yet.
                raise AccountReadingUnsettled("a triggered order is not placed yet")
            row = requests.ask_for_order(
                "/fapi/v1/order",
                {"symbol": symbol, "orderId": order.placed_order_id},
                "triggered order",
            )
            if row is None:
                raise AccountReadingUnsettled("a triggered order cannot be found yet")
            _same(row, "orderId", order.placed_order_id)
            return _outcome(requests, _order(row, symbol))

        return self._read(compose)
