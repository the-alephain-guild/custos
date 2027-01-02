"""Structural contracts for the Nautilus runtime objects used by the adapter."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Protocol

from nautilus_trader.common import LogColor
from nautilus_trader.model import (
    Bar,
    BarType,
    ClientOrderId,
    Currency,
    InstrumentId,
    Money,
    OrderSide,
    OrderType,
    PositionSide,
    Price,
    Quantity,
    StrategyId,
    TimeInForce,
    TrailingOffsetType,
    TriggerType,
    Venue,
)


class Order(Protocol):
    @property
    def client_order_id(self) -> ClientOrderId: ...
    @property
    def instrument_id(self) -> InstrumentId: ...
    @property
    def is_closed(self) -> bool: ...
    @property
    def is_open(self) -> bool: ...
    @property
    def is_pending_cancel(self) -> bool: ...
    @property
    def is_reduce_only(self) -> bool: ...
    @property
    def leaves_qty(self) -> Quantity: ...
    @property
    def filled_qty(self) -> Quantity: ...
    @property
    def order_type(self) -> OrderType: ...
    @property
    def price(self) -> Price | None: ...
    @property
    def quantity(self) -> Quantity: ...
    @property
    def side(self) -> OrderSide: ...
    @property
    def strategy_id(self) -> object: ...
    @property
    def tags(self) -> list[str] | None: ...
    @property
    def trigger_price(self) -> Price | None: ...
    @property
    def ts_init(self) -> int: ...


class Position(Protocol):
    @property
    def avg_px_open(self) -> float: ...
    @property
    def instrument_id(self) -> InstrumentId: ...
    @property
    def is_closed(self) -> bool: ...
    @property
    def is_long(self) -> bool: ...
    @property
    def is_short(self) -> bool: ...
    @property
    def quantity(self) -> Quantity: ...
    @property
    def side(self) -> PositionSide: ...
    @property
    def strategy_id(self) -> StrategyId: ...
    @property
    def ts_opened(self) -> int: ...
    @property
    def ts_last(self) -> int: ...


class Instrument(Protocol):
    """The instrument surface the adapter actually uses.

    2.0 exposes concrete instrument types (CurrencyPair, CryptoPerpetual, ...)
    with no shared `Instrument` base on the Python side, so the contract is
    stated structurally here. `FixedRiskSizer` accepts `Any`, so a structural
    type is enough for the one place that hands an instrument to nautilus.
    """

    @property
    def price_precision(self) -> int: ...
    @property
    def price_increment(self) -> Price: ...
    @property
    def size_precision(self) -> int: ...
    @property
    def size_increment(self) -> Quantity: ...
    @property
    def base_currency(self) -> Currency: ...
    @property
    def quote_currency(self) -> Currency: ...
    @property
    def min_quantity(self) -> Quantity | None: ...
    @property
    def min_notional(self) -> Money | None: ...
    def make_qty(self, value: Decimal | Quantity | float | str) -> Quantity: ...
    def make_price(self, value: Decimal | Price | float | str) -> Price: ...


class Cache(Protocol):
    def account_for_venue(self, venue: Venue) -> Account | None: ...
    def bars(self, bar_type: BarType) -> list[Bar] | None: ...
    def bar(self, bar_type: BarType) -> Bar | None: ...
    def instrument(self, instrument_id: InstrumentId) -> Instrument | None: ...
    def order(self, client_order_id: ClientOrderId) -> Order | None: ...
    def orders_open(self, *, instrument_id: InstrumentId | None = ...) -> list[Order]: ...
    def positions_open(self, *, instrument_id: InstrumentId | None = ...) -> list[Position]: ...


class Clock(Protocol):
    def timestamp_ns(self) -> int: ...


class Indicator(Protocol):
    @property
    def initialized(self) -> bool: ...
    @property
    def value(self) -> object: ...


class Logger(Protocol):
    def debug(self, message: str, color: LogColor | None = ...) -> None: ...
    def error(self, message: str, color: LogColor | None = ...) -> None: ...
    def info(self, message: str, color: LogColor | None = ...) -> None: ...
    def warning(self, message: str, color: LogColor | None = ...) -> None: ...


class OrderFactory(Protocol):
    @property
    def trader_id(self) -> object: ...
    def generate_client_order_id(self) -> ClientOrderId: ...
    def market(
        self,
        *,
        instrument_id: InstrumentId,
        order_side: OrderSide,
        quantity: Quantity,
        time_in_force: TimeInForce,
        reduce_only: bool = ...,
        tags: list[str] | None = ...,
        client_order_id: ClientOrderId | None = ...,
    ) -> Order: ...
    def limit(
        self,
        *,
        instrument_id: InstrumentId,
        order_side: OrderSide,
        quantity: Quantity,
        price: Price,
        time_in_force: TimeInForce,
        reduce_only: bool = ...,
        tags: list[str] | None = ...,
        client_order_id: ClientOrderId | None = ...,
    ) -> Order: ...
    def stop_market(
        self,
        *,
        instrument_id: InstrumentId,
        order_side: OrderSide,
        quantity: Quantity,
        trigger_price: Price,
        time_in_force: TimeInForce,
        reduce_only: bool = ...,
        tags: list[str] | None = ...,
        client_order_id: ClientOrderId | None = ...,
    ) -> Order: ...
    def trailing_stop_market(
        self,
        *,
        instrument_id: InstrumentId,
        order_side: OrderSide,
        quantity: Quantity,
        trailing_offset: Decimal,
        activation_price: Price,
        trigger_type: TriggerType,
        trailing_offset_type: TrailingOffsetType,
        time_in_force: TimeInForce,
        reduce_only: bool = ...,
        tags: list[str] | None = ...,
    ) -> Order: ...


class Balance(Protocol):
    @property
    def free(self) -> Money: ...


class Account(Protocol):
    @property
    def account_type(self) -> object: ...
    def balances(self) -> Mapping[Currency, Balance]: ...
    def balance_free(self, currency: Currency | None = ...) -> Money | None: ...
    def balance_total(self, currency: Currency | None = ...) -> Money | None: ...


class Portfolio(Protocol):
    def account(self, venue: Venue) -> Account | None: ...
    def equity(self, venue: Venue) -> Mapping[Currency, Money]: ...
    def missing_price_instruments(self, venue: Venue) -> set[InstrumentId]: ...
