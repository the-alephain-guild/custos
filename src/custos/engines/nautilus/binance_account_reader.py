"""Read one Binance USD-M account: how it stands, and what became of a single order.

Every read here is a GET. The takeover comparison and the order probe share it, so that
the two can never disagree about how a Binance answer is to be read. A method that is
missing for a new use belongs here, not in a second reader.

All methods block; call them off the event loop. A response that is not in the documented
shape raises. It is never read as an empty account, an absent order or a zero.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from custos.engines.nautilus.binance_ledger import BinanceVenueLedgerError
from custos.engines.nautilus.binance_takeover import (
    OrderOutcome,
    Side,
    SymbolSettings,
    VenueAccount,
    VenueOpenOrder,
    VenuePosition,
    VenueTrade,
)

_NO_SUCH_ORDER = -2013
_TRADE_PAGE = 1000
# Binance refuses a trade query over a span longer than seven days.
_TRADE_WINDOW_MS = 7 * 24 * 60 * 60 * 1000 - 1

_RESTING = frozenset({"NEW", "PARTIALLY_FILLED"})
_OVER = frozenset({"FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH"})
_ALGO_WAITING = frozenset({"NEW"})
_ALGO_TRIGGERED = frozenset({"TRIGGERING", "TRIGGERED", "FINISHED"})
_ALGO_OVER = frozenset({"CANCELED", "EXPIRED", "REJECTED"})
_SIDES: dict[str, Side] = {"BUY": "buy", "SELL": "sell"}


class AccountReadingUnsettled(RuntimeError):
    """Two answers of the venue do not fit together yet; read again."""


class BinanceSignedReads(Protocol):
    """What the reader needs of ``BinanceVenueLedgerSource``."""

    @property
    def futures(self) -> bool: ...
    def signed_read(self, path: str, parameters: Mapping[str, Any]) -> Any: ...
    def server_time_ms(self) -> int: ...


def _row(value: object, what: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise BinanceVenueLedgerError(f"Binance {what} response is not an object")
    return value


def _rows(value: object, what: str) -> list[Mapping[str, Any]]:
    if not isinstance(value, list) or any(not isinstance(row, Mapping) for row in value):
        raise BinanceVenueLedgerError(f"Binance {what} response is not a list of rows")
    return value


def _text(row: Mapping[str, Any], field: str) -> str:
    value = row.get(field)
    if not isinstance(value, str) or not value:
        raise BinanceVenueLedgerError(f"Binance row has no {field}")
    return value


def _amount(row: Mapping[str, Any], field: str) -> Decimal:
    # Binance writes amounts as strings. A JSON number was already rounded on the way in.
    text = _text(row, field)
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise BinanceVenueLedgerError(f"Binance {field} is not a decimal") from exc
    if not value.is_finite():
        raise BinanceVenueLedgerError(f"Binance {field} is not finite")
    return value


def _integer(row: Mapping[str, Any], field: str) -> int:
    value = row.get(field)
    if type(value) is not int or value < 0:
        raise BinanceVenueLedgerError(f"Binance row has no exact {field}")
    return value


def _flag(row: Mapping[str, Any], field: str) -> bool:
    value = row.get(field)
    if type(value) is not bool:
        raise BinanceVenueLedgerError(f"Binance account configuration has no {field}")
    return value


def _same(row: Mapping[str, Any], field: str, expected: object) -> None:
    if row.get(field) != expected:
        raise BinanceVenueLedgerError(f"Binance answered about another {field}")


class BinanceAccountReader:
    """The account behind one key, on Demo or live alike."""

    def __init__(self, reads: BinanceSignedReads) -> None:
        if not reads.futures:
            raise BinanceVenueLedgerError("the account reader covers USD-M futures only")
        self._reads = reads

    def server_time_ms(self) -> int:
        return self._reads.server_time_ms()

    def account(self, symbols: Sequence[str]) -> VenueAccount:
        """The whole account, and the margin settings of ``symbols``.

        Several requests make up one reading, so the account can move between them. Read it
        twice and compare before relying on it.
        """
        account = _row(self._reads.signed_read("/fapi/v3/account", {}), "account")
        config = _row(self._reads.signed_read("/fapi/v1/accountConfig", {}), "configuration")
        assets = tuple(
            sorted(
                (_text(row, "asset"), _amount(row, "walletBalance"))
                for row in _rows(account.get("assets"), "assets")
            )
        )
        positions = [
            VenuePosition(
                _text(row, "symbol"), _text(row, "positionSide"), _amount(row, "positionAmt")
            )
            for row in _rows(account.get("positions"), "positions")
        ]
        return VenueAccount(
            assets=assets,
            positions=tuple(
                sorted(
                    (row for row in positions if row.quantity != 0),
                    key=lambda row: (row.symbol, row.position_side),
                )
            ),
            open_orders=self.open_orders(),
            settings=tuple(self.symbol_settings(symbol) for symbol in sorted(set(symbols))),
            multi_assets_margin=_flag(config, "multiAssetsMargin"),
            dual_side_position=_flag(config, "dualSidePosition"),
        )

    def open_orders(self) -> tuple[VenueOpenOrder, ...]:
        """Every order the account is working, on any symbol; conditional ones are listed apart."""
        # Asked without a symbol, both answer for the whole account and have no pages.
        found = [
            VenueOpenOrder(_text(row, "clientOrderId"), _text(row, "symbol"), False)
            for row in _rows(self._reads.signed_read("/fapi/v1/openOrders", {}), "open orders")
        ] + [
            VenueOpenOrder(_text(row, "clientAlgoId"), _text(row, "symbol"), True)
            for row in _rows(
                self._reads.signed_read("/fapi/v1/openAlgoOrders", {}), "open conditional orders"
            )
        ]
        return tuple(sorted(found, key=lambda row: (row.symbol, row.venue_id, row.conditional)))

    def symbol_settings(self, symbol: str) -> SymbolSettings:
        rows = _rows(
            self._reads.signed_read("/fapi/v1/symbolConfig", {"symbol": symbol}),
            "symbol configuration",
        )
        if len(rows) != 1:
            raise BinanceVenueLedgerError("Binance answered no single symbol configuration")
        _same(rows[0], "symbol", symbol)
        return SymbolSettings(symbol, _text(rows[0], "marginType"), _integer(rows[0], "leverage"))

    def order_outcome(self, symbol: str, venue_id: str) -> OrderOutcome:
        """What became of an ordinary order, by the id it was placed under.

        ``unknown`` also covers an order Binance no longer keeps: one that ended without a
        fill is dropped three days after it was made, any order after ninety.
        """
        row = self._lookup(
            "/fapi/v1/order", {"symbol": symbol, "origClientOrderId": venue_id}, "order"
        )
        if row is None:
            return OrderOutcome("unknown")
        _same(row, "clientOrderId", venue_id)
        return self._ordinary(symbol, row)

    def conditional_order_outcome(self, symbol: str, venue_id: str) -> OrderOutcome:
        """What became of a conditional order, with the fills of the order it triggered."""
        row = self._lookup("/fapi/v1/algoOrder", {"clientAlgoId": venue_id}, "conditional order")
        if row is None:
            return OrderOutcome("unknown")
        _same(row, "clientAlgoId", venue_id)
        _same(row, "symbol", symbol)
        status = _text(row, "algoStatus")
        if status not in _ALGO_WAITING | _ALGO_TRIGGERED | _ALGO_OVER:
            raise BinanceVenueLedgerError(f"Binance conditional order status {status!r} is unknown")
        placed = row.get("actualOrderId")
        if placed in (None, "", "0"):
            if status in _ALGO_WAITING:
                return OrderOutcome("resting")
            if status in _ALGO_OVER:
                return OrderOutcome("over")
            # It went off, and the order it became has no number yet.
            raise AccountReadingUnsettled("a triggered order is not placed yet")
        if not isinstance(placed, str) or not placed.isascii() or not placed.isdecimal():
            raise BinanceVenueLedgerError("Binance conditional order has no exact actualOrderId")
        order = self._lookup(
            "/fapi/v1/order", {"symbol": symbol, "orderId": int(placed)}, "triggered order"
        )
        if order is None:
            raise AccountReadingUnsettled("a triggered order cannot be found yet")
        _same(order, "orderId", int(placed))
        return self._ordinary(symbol, order)

    def _ordinary(self, symbol: str, row: Mapping[str, Any]) -> OrderOutcome:
        _same(row, "symbol", symbol)
        status = _text(row, "status")
        if status not in _RESTING | _OVER:
            raise BinanceVenueLedgerError(f"Binance order status {status!r} is unknown")
        filled = _amount(row, "executedQty")
        trades: tuple[VenueTrade, ...] = ()
        if filled != 0:
            trades = self.order_trades(
                symbol,
                _integer(row, "orderId"),
                from_ms=_integer(row, "time"),
                to_ms=_integer(row, "updateTime"),
            )
            if sum((trade.quantity for trade in trades), Decimal(0)) != filled:
                raise AccountReadingUnsettled("the trades of an order do not add up to its fill")
        return OrderOutcome("resting" if status in _RESTING else "over", filled, trades)

    def order_trades(
        self, symbol: str, order_id: int, *, from_ms: int, to_ms: int
    ) -> tuple[VenueTrade, ...]:
        """The trades of one order between two moments, both included.

        The span is asked for in full: without one Binance answers the last seven days only,
        and says nothing of what it left out.
        """
        trades: dict[str, VenueTrade] = {}
        start = from_ms
        while start <= to_ms:
            end = min(to_ms, start + _TRADE_WINDOW_MS)
            rows = _rows(
                self._reads.signed_read(
                    "/fapi/v1/userTrades",
                    {
                        "symbol": symbol,
                        "orderId": order_id,
                        "startTime": start,
                        "endTime": end,
                        "limit": _TRADE_PAGE,
                    },
                ),
                "trades",
            )
            if len(rows) >= _TRADE_PAGE:
                raise BinanceVenueLedgerError("one order has more trades than a page holds")
            for row in rows:
                _same(row, "symbol", symbol)
                _same(row, "orderId", order_id)
                side = _SIDES.get(_text(row, "side"))
                if side is None:
                    raise BinanceVenueLedgerError("Binance trade side is unknown")
                trade_id = str(_integer(row, "id"))
                if trade_id in trades:
                    raise BinanceVenueLedgerError("Binance repeated a trade")
                trades[trade_id] = VenueTrade(trade_id, side, _amount(row, "qty"))
            start = end + 1
        return tuple(trades.values())

    def _lookup(
        self, path: str, parameters: Mapping[str, Any], what: str
    ) -> Mapping[str, Any] | None:
        try:
            return _row(self._reads.signed_read(path, parameters), what)
        except BinanceVenueLedgerError as exc:
            if exc.code == _NO_SUCH_ORDER:
                return None
            raise
