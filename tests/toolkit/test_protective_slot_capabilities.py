"""What the simulated venue does with several reduce-only stops on one position.

A strategy that protects parts of a position separately, and replaces a stop by
placing the new one before cancelling the old, relies on the venue for three
things: it accepts stops whose total exceeds the position, it never lets
reduce-only orders flip the position, and it says what happens when two stops
for the same part both trigger before the old one is cancelled. These cases pin
that behaviour on NautilusTrader's own matching engine, so a change to it shows
up here rather than as a wrong position.

They exercise the engine directly, not the toolkit: they are the evidence a
capability entry for the backtest venue is registered on.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

import pytest

pytest.importorskip("nautilus_trader")

from nautilus_trader.backtest import BacktestEngine
from nautilus_trader.config import BacktestEngineConfig, LoggerConfig
from nautilus_trader.model import (
    AccountType,
    AggressorSide,
    Currency,
    Money,
    OmsType,
    OrderSide,
    Price,
    Quantity,
    TimeInForce,
    TriggerType,
    Venue,
)
from nautilus_trader.testkit.providers import TestInstrumentProvider
from nautilus_trader.trading import Strategy

from tests.fixtures import nt_data_stubs as TestDataStubs

USDT = Currency.from_str("USDT")
_INSTRUMENT = TestInstrumentProvider.btcusdt_perp_binance()
_VENUE = Venue("BINANCE")
_SECOND = 1_000_000_000


@dataclass(frozen=True)
class StopSpec:
    name: str
    quantity: str
    trigger: str


@dataclass
class Outcome:
    filled: dict[str, str] = field(default_factory=dict)
    rejected: set[str] = field(default_factory=set)
    canceled: set[str] = field(default_factory=set)
    accepted: set[str] = field(default_factory=set)
    resized: dict[str, str] = field(default_factory=dict)
    net_position: Decimal = Decimal("0")


class _StopProbe(Strategy):
    """Opens a long, then places the given reduce-only stop-market sells."""

    def __new__(cls, *args: object, **kwargs: object):
        return super().__new__(cls)

    def __init__(self, entry: str, stops: list[StopSpec], partial_exit: str | None) -> None:
        super().__init__()
        self._entry = entry
        self._stops = stops
        self._partial_exit = partial_exit
        self._names: dict[str, str] = {}
        self._protected = False
        self.outcome = Outcome()

    def on_start(self) -> None:
        self.subscribe_quotes(_INSTRUMENT.id)
        self.subscribe_trades(_INSTRUMENT.id)
        self.submit_order(
            self.order_factory.market(
                instrument_id=_INSTRUMENT.id,
                order_side=OrderSide.BUY,
                quantity=Quantity.from_str(self._entry),
            )
        )

    def on_position_opened(self, event) -> None:
        if self._protected:
            return
        self._protected = True
        for spec in self._stops:
            order = self.order_factory.stop_market(
                instrument_id=_INSTRUMENT.id,
                order_side=OrderSide.SELL,
                quantity=Quantity.from_str(spec.quantity),
                trigger_price=Price.from_str(spec.trigger),
                trigger_type=TriggerType.LAST_PRICE,
                time_in_force=TimeInForce.GTC,
                reduce_only=True,
            )
            self._names[str(order.client_order_id)] = spec.name
            self.submit_order(order)
        if self._partial_exit is not None:
            order = self.order_factory.market(
                instrument_id=_INSTRUMENT.id,
                order_side=OrderSide.SELL,
                quantity=Quantity.from_str(self._partial_exit),
                reduce_only=True,
            )
            self._names[str(order.client_order_id)] = "partial_exit"
            self.submit_order(order)

    def _name(self, event) -> str | None:
        return self._names.get(str(event.client_order_id))

    def on_order_accepted(self, event) -> None:
        if (name := self._name(event)) is not None:
            self.outcome.accepted.add(name)

    def on_order_filled(self, event) -> None:
        if (name := self._name(event)) is not None:
            prior = self.outcome.filled.get(name, "0")
            total = Quantity.from_str(prior).as_decimal() + event.last_qty.as_decimal()
            self.outcome.filled[name] = str(total)

    def on_order_updated(self, event) -> None:
        if (name := self._name(event)) is not None:
            self.outcome.resized[name] = str(event.quantity)

    def on_order_rejected(self, event) -> None:
        if (name := self._name(event)) is not None:
            self.outcome.rejected.add(name)

    def on_order_canceled(self, event) -> None:
        if (name := self._name(event)) is not None:
            self.outcome.canceled.add(name)

    def on_stop(self) -> None:
        net = self.portfolio.net_position(_INSTRUMENT.id)
        self.outcome.net_position = Decimal(str(net))


def _ticks(price: float, ts: int) -> list:
    return [
        TestDataStubs.quote_tick(
            _INSTRUMENT, bid_price=price, ask_price=price, ts_event=ts, ts_init=ts
        ),
        TestDataStubs.trade_tick(
            _INSTRUMENT,
            price=price,
            size=1.0,
            aggressor_side=AggressorSide.SELL,
            ts_event=ts,
            ts_init=ts,
        ),
    ]


def _run(
    prices: list[float],
    entry: str,
    stops: list[StopSpec],
    *,
    partial_exit: str | None = None,
    use_reduce_only: bool = True,
) -> Outcome:
    engine = BacktestEngine(config=BacktestEngineConfig(logging=LoggerConfig(bypass_logging=True)))
    engine.add_venue(
        venue=_VENUE,
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=USDT,
        starting_balances=[Money(1_000_000, USDT)],
        use_reduce_only=use_reduce_only,
    )
    engine.add_instrument(_INSTRUMENT)
    data = []
    for i, price in enumerate(prices):
        data.extend(_ticks(price, (i + 1) * _SECOND))
    engine.add_data(data)
    probe = _StopProbe(entry, stops, partial_exit)
    engine.add_strategy(probe)
    try:
        engine.run()
    finally:
        engine.dispose()
    return probe.outcome


def test_a_second_full_size_stop_never_opens_a_short() -> None:
    """One part, replaced by place-then-cancel: both stops are live when the price
    gaps through them."""
    outcome = _run(
        [100, 100, 99, 94, 89, 88],
        "1.000",
        [StopSpec("new", "1.000", "95.0"), StopSpec("old", "1.000", "90.0")],
    )

    assert outcome.accepted == {"new", "old"}
    assert outcome.filled == {"new": "1.000"}
    assert "old" in outcome.canceled
    assert outcome.net_position == 0


def test_stops_whose_total_exceeds_the_position_are_all_accepted() -> None:
    outcome = _run(
        [100, 100, 99],
        "1.000",
        [
            StopSpec("core", "0.800", "85.0"),
            StopSpec("addon_old", "0.200", "90.0"),
            StopSpec("addon_new", "0.200", "93.0"),
        ],
    )

    assert outcome.accepted == {"core", "addon_old", "addon_new"}
    assert outcome.rejected == set()


def test_after_a_fill_every_other_resting_reduce_only_order_grows_to_the_position() -> None:
    """The simulated venue resizes resting reduce-only orders to the remaining position.

    The add-on part (0.2) is being replaced: the new stop at 93 and the old at 90 are
    both live, the core part (0.8) rests at 85. When the new add-on stop fills, the
    engine resizes the old add-on stop from 0.2 to the whole remaining 0.8, so at 90
    it closes everything and the core stop is cancelled -- although the price never
    reached 85. A per-part stop does not stay per-part on this venue.
    """
    outcome = _run(
        [100, 100, 99, 92, 89, 88],
        "1.000",
        [
            StopSpec("core", "0.800", "85.0"),
            StopSpec("addon_old", "0.200", "90.0"),
            StopSpec("addon_new", "0.200", "93.0"),
        ],
    )

    assert outcome.filled == {"addon_new": "0.200", "addon_old": "0.800"}
    assert outcome.resized["addon_old"] == "0.800"
    assert "core" in outcome.canceled
    assert outcome.net_position == 0


def test_a_partial_exit_resizes_a_smaller_stop_to_the_whole_remaining_position() -> None:
    """Without any replacement: halving the position lets the add-on stop close it all."""
    outcome = _run(
        [100, 100, 100, 100],
        "1.000",
        [StopSpec("core", "0.800", "85.0"), StopSpec("addon", "0.200", "90.0")],
        partial_exit="0.400",
    )

    assert outcome.filled == {"partial_exit": "0.400"}
    assert outcome.resized == {"core": "0.600", "addon": "0.600"}
    assert outcome.net_position == Decimal("0.6")


def test_a_stop_larger_than_the_remaining_position_closes_it_and_no_more() -> None:
    outcome = _run([100, 100, 99, 94, 93], "1.000", [StopSpec("large", "1.200", "95.0")])

    assert outcome.accepted == {"large"}
    assert outcome.filled == {"large": "1.000"}
    assert outcome.net_position == 0


def test_a_partial_reduce_only_exit_is_accepted_while_two_stops_rest() -> None:
    outcome = _run(
        [100, 100, 100, 100],
        "1.000",
        [StopSpec("core", "0.500", "85.0"), StopSpec("addon", "0.500", "90.0")],
        partial_exit="0.500",
    )

    assert outcome.filled == {"partial_exit": "0.500"}
    assert outcome.rejected == set()
    assert outcome.net_position == Decimal("0.5")


def test_a_sell_stop_already_above_the_market_fills_at_once() -> None:
    """A tightened stop computed from an earlier high can sit above the last price.
    This venue configuration accepts it and fills it immediately; a live venue may
    refuse such an order instead, so callers must not rely on either outcome."""
    outcome = _run([100, 100, 99, 98], "1.000", [StopSpec("through", "1.000", "101.0")])

    assert outcome.accepted == {"through"}
    assert outcome.filled == {"through": "1.000"}
    assert outcome.net_position == 0


def test_without_reduce_only_support_the_venue_refuses_every_reduce_only_order() -> None:
    """Turning the setting off is no escape from the resizing: protective stops and
    the partial exit are all refused and the position is left unprotected."""
    outcome = _run(
        [100, 100, 100, 100],
        "1.000",
        [StopSpec("core", "0.800", "85.0"), StopSpec("addon", "0.200", "90.0")],
        partial_exit="0.400",
        use_reduce_only=False,
    )

    assert outcome.rejected == {"core", "addon", "partial_exit"}
    assert outcome.filled == {}
    assert outcome.net_position == 1
