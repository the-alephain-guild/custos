"""Exits on a cash account whose coins the strategy's own stops hold.

Run through the simulated exchange with a cash account, where a resting stop locks the coins
it would sell. ``_Spot`` refuses nothing by itself: what an exit could not sell before was
sized to zero, and the position stayed.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit.config import load_config  # noqa: E402
from custos_toolkit.signals.types import SignalDirection  # noqa: E402
from custos_toolkit_nautilus.adapter.trading_config import (  # noqa: E402
    NautilusTradingStrategyConfig,
    build_nautilus_base_config,
)
from nautilus_trader.backtest import BacktestEngine  # noqa: E402
from nautilus_trader.config import BacktestEngineConfig, LoggerConfig  # noqa: E402
from nautilus_trader.execution import StaticLatencyModel  # noqa: E402
from nautilus_trader.model import (  # noqa: E402
    AccountType,
    AggressorSide,
    Currency,
    Money,
    OmsType,
    QuoteTick,
    TradeId,
    TradeTick,
)
from nautilus_trader.testkit.providers import TestInstrumentProvider  # noqa: E402

from tests.toolkit.test_protective_slots_on_engine import (  # noqa: E402
    _HOUR_NS,
    _VENUE,
    _config,
    _enter,
    _exit,
    _market_data,
    _Scripted,
)

_SPOT = TestInstrumentProvider.btcusdt_binance()
_BTC, _USDT = Currency.from_str("BTC"), Currency.from_str("USDT")
_FLAT = ("80000", "80100", "79900", "80000")
_MS = 1_000_000
_TICK_MS = 10
# 0.1 coin at 80,000; the hybrid safety stop rests 20 % below, the exchange stop 2 %.
_STOP_AT = {"hybrid": Decimal("64000"), "exchange": Decimal("78400")}


class _Spot(_Scripted):
    """Writes down, after every order event, what is held and what stops cover of it."""

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.track: list[tuple[int, Decimal, Decimal]] = []
        self.said: list[str] = []

    @property
    def log(self):
        real, said = super().log, self.said

        class _Log:
            def __getattr__(self, name):
                def say(message, *args, **kwargs):
                    if name in ("warning", "error"):
                        said.append(str(message))
                    return getattr(real, name)(message, *args, **kwargs)

                return say

        return _Log()

    def _look(self) -> None:
        held = sum((p.quantity.as_decimal() for p in self.cache.positions_open()), Decimal(0))
        rests = sum(
            (
                o.leaves_qty.as_decimal()
                for o in self.cache.orders_open()
                if o.order_type.name == "STOP_MARKET" and not o.is_pending_cancel
            ),
            Decimal(0),
        )
        self.track.append((self.clock.timestamp_ns(), held, rests))

    def on_stop(self) -> None:
        # Before the end of the run cancels them.
        self.rest = [
            (o.trigger_price.as_decimal(), o.leaves_qty.as_decimal())
            for o in self.cache.orders_open()
            if o.order_type.name == "STOP_MARKET"
        ]
        super().on_stop()

    def on_order_canceled(self, event) -> None:
        super().on_order_canceled(event)
        self._look()

    def on_order_filled(self, event) -> None:
        super().on_order_filled(event)
        self._look()

    def on_order_accepted(self, event) -> None:
        super().on_order_accepted(event)
        self._look()

    def bare_ns(self) -> int:
        """How long something was held that no stop covered, after the first stop rested."""
        first = next(i for i, (_, held, rests) in enumerate(self.track) if held and rests >= held)
        bare = 0
        for (at, held, rests), (then, _, _) in zip(
            self.track[first:], self.track[first + 1 :], strict=False
        ):
            bare += then - at if rests < held else 0
        return bare


class _Result:
    def __init__(self, engine: BacktestEngine, strategy: _Spot) -> None:
        orders = sorted(engine.cache.orders(), key=lambda o: o.ts_init)
        self.strategy = strategy
        self.rest = strategy.rest
        self.held = sum(
            (p.quantity.as_decimal() for p in engine.cache.positions_open()), Decimal(0)
        )
        self.sold = [
            o.filled_qty.as_decimal()
            for o in orders
            if o.order_type.name == "MARKET"
            and o.side.name == "SELL"
            and o.filled_qty.as_double() > 0
        ]
        self.bought = [
            (o.order_type.name, o.quantity.as_decimal()) for o in orders if o.side.name == "BUY"
        ]
        self.stops = [
            (o.trigger_price.as_decimal(), o.quantity.as_decimal())
            for o in orders
            if o.order_type.name == "STOP_MARKET"
        ]


def _run(
    tmp_path,
    mode: str,
    script,
    *,
    latency_ms: int = 0,
    ticks=(),
    bars: int = 7,
    kind: type[_Spot] = _Spot,
    risk: str = "",
    ohlc=None,
    coins: str = "0",
    prepare=lambda _engine, _strategy: None,
) -> _Result:
    _config(tmp_path, direction="both")
    path = tmp_path / "config.yaml"
    text = path.read_text(encoding="utf-8").replace("value: strategy", f"value: {mode}")
    text = text.replace("value: binance_perpetual", "value: binance")
    # No take-profit: a spot venue would hold no coins for it beside the stop.
    head, tail = text.split("    take_profit:\n")
    path.write_text(head + risk + "    take_profit:\n      method:\n        value: none\n")
    config = NautilusTradingStrategyConfig(**build_nautilus_base_config(load_config(path)))
    strategy = kind(config, script, {})
    bars = len(ohlc) if ohlc else bars
    seen: list[list] = []

    def on_post_bar(ctx, bar) -> None:
        rests = [
            (o.trigger_price.as_decimal(), o.leaves_qty.as_decimal())
            for o in strategy.cache.orders_open()
            if o.order_type.name == "STOP_MARKET"
        ]
        seen.append(rests)

    strategy.on_post_bar = on_post_bar
    engine = BacktestEngine(
        BacktestEngineConfig(logging=LoggerConfig(bypass_logging=True), run_analysis=False)
    )
    latency = StaticLatencyModel(base_latency_nanos=latency_ms * _MS) if latency_ms else None
    engine.add_venue(
        _VENUE,
        OmsType.NETTING,
        AccountType.CASH,
        [Money(100_000, _USDT), Money(Decimal(coins), _BTC)],
        latency_model=latency,
    )
    engine.add_instrument(_SPOT)
    engine.add_strategy(strategy)
    engine.add_data(_market_data(strategy, ohlc or [_FLAT] * bars, instrument=_SPOT))
    size = _SPOT.make_qty(100)
    # A tick every hundredth of a second after each bar, for latency to have a market to act on.
    prices = {}
    for hour in range(1, bars + 2):
        for step in range(1, 250):
            prices[hour * _HOUR_NS + step * _TICK_MS * _MS] = "80000"
    for hour, offset_ms, price in ticks:
        for at in [at for at in prices if at >= hour * _HOUR_NS + offset_ms * _MS]:
            prices[at] = price
        prices[hour * _HOUR_NS + offset_ms * _MS] = price
    data: list = []
    for n, (at, text) in enumerate(sorted(prices.items())):
        price = _SPOT.make_price(Decimal(text))
        data.append(QuoteTick(_SPOT.id, price, price, size, size, at, at))
        data.append(
            TradeTick(_SPOT.id, price, size, AggressorSide.NO_AGGRESSOR, TradeId(f"t{n}"), at, at)
        )
    engine.add_data(data)
    prepare(engine, strategy)
    try:
        engine.run()
        result = _Result(engine, strategy)
    finally:
        engine.dispose()
    result.rested = seen
    return result


def _contain(s, ctx, _bar) -> None:
    s.close_all_positions_with_fallback(ctx.instrument_id)


def _flatten(s, ctx, _bar) -> None:
    """A runner that ends the run flat, leaves the stops to the strategy and asks again."""
    s.prepare_shutdown("flatten")
    for _ in range(3):
        s.close_all_positions_with_fallback(ctx.instrument_id)


def _emergency(s, _ctx, _bar) -> None:
    s.emergency_close()


def _enter_short(s, ctx, bar):
    signal = _enter("8000")(s, ctx, bar)
    signal.direction = SignalDirection.ENTER_SHORT
    return signal


_TENTH = Decimal("0.1")
_WAYS_OUT = {
    "exit": _exit(),
    "reversal": _enter_short,
    "contain": _contain,
    "flatten": _flatten,
    "emergency": _emergency,
}


@pytest.mark.parametrize("latency_ms", [0, 100, 400])
@pytest.mark.parametrize("way", _WAYS_OUT)
@pytest.mark.parametrize("mode", _STOP_AT)
def test_every_way_out_sells_all_the_coins_the_stop_held(tmp_path, mode, way, latency_ms) -> None:
    script = {0: _enter("8000"), 2: _WAYS_OUT[way]}
    ran = _run(tmp_path, mode, script, latency_ms=latency_ms)
    assert ran.rested[2] == [(_STOP_AT[mode], _TENTH)]
    assert (ran.sold, ran.held) == ([_TENTH], 0)
    assert ran.rest == []
    assert ran.strategy._contexts[_SPOT.id].spot_release is None


@pytest.mark.parametrize("latency_ms", [0, 100, 400])
@pytest.mark.parametrize("mode", _STOP_AT)
def test_a_partial_exit_leaves_the_rest_with_its_stop_at_the_same_price(
    tmp_path, mode, latency_ms
) -> None:
    ran = _run(tmp_path, mode, {0: _enter("8000"), 2: _exit("3000")}, latency_ms=latency_ms)
    assert (ran.sold, ran.held) == ([Decimal("0.0375")], Decimal("0.0625"))
    assert ran.stops == [(_STOP_AT[mode], _TENTH), (_STOP_AT[mode], Decimal("0.0625"))]
    assert ran.rested[-1] == [ran.stops[-1]]


@pytest.mark.parametrize("latency_ms", [100, 200, 400])
def test_the_position_is_without_a_stop_for_two_trips_to_the_venue(tmp_path, latency_ms) -> None:
    """One for the sale, one more for the stop put back after a partial exit, from the moment
    the cancel is known. The simulated venue answers at once and shows the balance at once, so
    this is a lower bound and says nothing of how long a real venue takes."""
    for trips, amount in ((1, None), (2, "3000")):
        script = {0: _enter("8000"), 2: _exit(amount)}
        ran = _run(tmp_path, "hybrid", script, latency_ms=latency_ms)
        bare_ms = ran.strategy.bare_ns() / _MS
        assert trips * latency_ms <= bare_ms <= trips * (latency_ms + _TICK_MS + 1)


_BREAK_EVEN = (
    "      break_even:\n        enabled:\n          value: true\n"
    "        activation_pct:\n          value: 0.0001\n"
)


class _SellsNothing(_Spot):
    """Whose sales at market are refused, or are taken and never sent on."""

    answer: bool | None = False

    def submit_order(self, order, *args, **kwargs):
        if order.order_type.name == "MARKET" and order.side.name == "SELL":
            return self.answer
        return super().submit_order(order, *args, **kwargs)


class _SwallowsSales(_SellsNothing):
    answer = None


@pytest.mark.parametrize("latency_ms", [0, 100, 400])
@pytest.mark.parametrize("way", ["exit", "contain", "flatten", "emergency"])
@pytest.mark.parametrize("mode", _STOP_AT)
@pytest.mark.parametrize(("kind", "waits_ms"), [(_SellsNothing, 0), (_SwallowsSales, 5_000)])
def test_a_sale_that_does_not_go_out_puts_the_stop_back_at_its_price(
    tmp_path, mode, way, latency_ms, kind, waits_ms
) -> None:
    """Without waiting for a bar: from the moment the cancel is known it takes the trip of the
    new stop, and for a sale nobody answers for five seconds more."""
    script = {0: _enter("8000"), 2: _WAYS_OUT[way]}
    # The simulated venue takes an order when time goes on: ticks until all of it is over.
    ticks = [(4, at, "80000") for at in range(2_500, 7_000, _TICK_MS)]
    ran = _run(tmp_path, mode, script, latency_ms=latency_ms, kind=kind, ticks=ticks)
    assert (ran.sold, ran.held) == ([], _TENTH)
    assert ran.stops == [(_STOP_AT[mode], _TENTH)] * 2
    assert ran.rest == [(_STOP_AT[mode], _TENTH)]
    bare_ms = ran.strategy.bare_ns() / _MS
    assert waits_ms <= bare_ms <= waits_ms + latency_ms + 2 * _TICK_MS


@pytest.mark.parametrize("latency_ms", [0, 100, 400])
@pytest.mark.parametrize("mode", ["exchange", "hybrid", "tick"])
def test_a_stop_moved_to_break_even_stays_there_over_a_partial_exit(
    tmp_path, mode, latency_ms
) -> None:
    """The exit at 81,000 takes 3,000 worth. In tick mode this is the only stop there is, and
    from then on it holds the coins as the others do."""
    up = ("81000", "81000", "81000", "81000")
    ran = _run(
        tmp_path,
        mode,
        {0: _enter("8000"), 4: _exit("3000")},
        latency_ms=latency_ms,
        risk=_BREAK_EVEN,
        ohlc=[_FLAT] * 3 + [up] * 5,
        ticks=[(5, 0, "81000")],
    )
    entry = Decimal("80000")
    assert ran.rested[5] == [(entry, _TENTH)]
    assert ran.sold == [Decimal("0.037037")]
    assert ran.rested[-1] == [(entry, Decimal("0.062963"))]
    assert not [line for line in ran.strategy.said if "denied" in line or "refused" in line]


@pytest.mark.parametrize("policy", ["preserve", None])
def test_a_stop_of_the_run_in_the_middle_of_it(tmp_path, policy) -> None:
    """The cancel is on its way. Told to preserve, the stop comes back; a run that just ends
    leaves nothing of the release behind."""

    def leave(s, ctx, bar):
        s._signal_execution_coordinator.execute_exit_for_pair(ctx, _exit()(s, ctx, bar), bar)
        assert ctx.spot_release is not None
        if policy is not None:
            s.prepare_shutdown(policy)

    bars = 4 if policy else 3
    ran = _run(tmp_path, "hybrid", {0: _enter("8000"), 1: leave}, latency_ms=400, bars=bars)
    assert ran.strategy._contexts[_SPOT.id].spot_release is None
    if policy is not None:
        assert ran.sold == []
        assert ran.stops[-1] == (_STOP_AT["hybrid"], _TENTH)
        assert len(ran.stops) == 2
