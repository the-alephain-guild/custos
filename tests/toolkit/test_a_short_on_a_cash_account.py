"""The engine shows a short on a cash account once coins are sold that it had no position for.
It is none: nothing buys it back."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit.signals.types import Signal, SignalDirection
from custos_toolkit_nautilus.adapter.coordinators.shutdown_repair import stops_cover_position
from custos_toolkit_nautilus.adapter.coordinators.spot_shorts import SAY_EVERY_NS
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode
from custos_toolkit_nautilus.adapter.strategy_core import NautilusStrategyCore
from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy
from nautilus_trader.backtest import BacktestEngine
from nautilus_trader.config import BacktestEngineConfig, LoggerConfig
from nautilus_trader.model import (
    AccountType,
    Currency,
    Money,
    OmsType,
    OrderSide,
    OrderType,
    QuoteTick,
    StrategyId,
)
from nautilus_trader.trading import StrategyConfig

from tests.toolkit._strategy_harness import Harness
from tests.toolkit.test_protective_slots_on_engine import _enter
from tests.toolkit.test_spot_release_on_engine import _FLAT, _SPOT, _VENUE, _run, _Spot

D = Decimal
_BTC, _USDT = Currency.from_str("BTC"), Currency.from_str("USDT")
_MODES = ["hybrid", "exchange", "tick"]


class _Left(_Spot):
    """What a start finds: coins, two stops of the run before, and no position."""

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.tried: list = []

    def submit_order(self, order, *args, **kwargs) -> bool:
        if order.side == OrderSide.BUY:
            self.tried.append(order)
        return super().submit_order(order, *args, **kwargs)

    def leave_stops(self, ctx, _bar) -> None:
        for quantity, price in (("0.06", "78400"), ("0.04", "60000")):
            self.submit_order(
                self.order_factory.stop_market(
                    instrument_id=ctx.instrument_id,
                    order_side=OrderSide.SELL,
                    quantity=_SPOT.make_qty(D(quantity)),
                    trigger_price=_SPOT.make_price(D(price)),
                )
            )


def _sold(
    tmp_path, mode: str, script=None, *, coins: str = "0.3"
) -> tuple[list, list, tuple, list]:
    """The first stop fills right after it was found, and the price then rises by a fifth and
    more. The buys, what rests after the last bar, what the strategy says of it, and the buys it
    tried to send."""
    seen: dict = {}

    def leave(s, ctx, bar):
        s.leave_stops(ctx, bar)

    def look(s, _ctx, _bar):
        seen["shorts"] = s.false_spot_shorts()

    high = ("97000", "97000", "97000", "97000")
    ran = _run(
        tmp_path,
        mode,
        {0: leave, 1: look, **(script or {})},
        kind=_Left,
        ticks=((2, 500, "78000"), *((hour, 0, "97000") for hour in range(4, 9))),
        ohlc=[_FLAT, _FLAT, _FLAT, high, high, high],
        coins=coins,
        prepare=lambda engine, _strategy: seen.update(cache=engine.cache),
    )
    return ran.bought, ran.rested[-1], seen["shorts"], ran.strategy.tried


@pytest.mark.parametrize("mode", _MODES)
def test_nothing_buys_it_back(tmp_path, mode) -> None:
    bought, rested, shorts, tried = _sold(tmp_path, mode)
    assert bought == [] and tried == []
    assert rested == [(D("60000"), D("0.04"))], "the coins that are left keep their stop"
    assert [(s.instrument_id, s.quantity) for s in shorts] == [(str(_SPOT.id), D("0.06"))]


def _native_close(s, _ctx, _bar) -> None:
    (position,) = s.cache.positions_open()
    s.close_position(position)


def _buy(s, ctx, _bar) -> None:
    order = s.order_factory.market(
        instrument_id=ctx.instrument_id,
        order_side=OrderSide.BUY,
        quantity=_SPOT.make_qty(D("0.06")),
    )
    assert s.submit_order(order) is False
    s.tried.clear()


def _buy_list(s, ctx, _bar) -> None:
    order = s.order_factory.market(
        instrument_id=ctx.instrument_id,
        order_side=OrderSide.BUY,
        quantity=_SPOT.make_qty(D("0.06")),
    )
    assert s.submit_order_list([order]) is False


def _leave_short(_s, ctx, bar) -> Signal:
    return Signal(
        direction=SignalDirection.EXIT_SHORT, price=D(str(bar.close)), pair=ctx.pair, metadata={}
    )


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize(
    "then",
    [
        _enter("8000"),
        _leave_short,
        lambda s, _ctx, _bar: s.emergency_close(),
        lambda s, ctx, _bar: s.close_all_positions_with_fallback(ctx.instrument_id),
        lambda s, ctx, _bar: s.close_all_positions(ctx.instrument_id),
        _native_close,
        _buy,
        _buy_list,
    ],
    ids=["entry", "exit", "emergency", "containment", "native, all", "native", "one", "list"],
)
def test_whoever_asks(tmp_path, mode, then) -> None:
    bought, rested, _, tried = _sold(tmp_path, mode, {2: then})
    assert bought == [] and tried == []
    assert rested == [(D("60000"), D("0.04"))]


def test_a_buy_that_rests_is_cancelled(tmp_path) -> None:
    """One this strategy placed before the coins were sold."""

    def leave(s, ctx, bar):
        s.leave_stops(ctx, bar)
        s.submit_order(
            s.order_factory.limit(
                instrument_id=ctx.instrument_id,
                order_side=OrderSide.BUY,
                quantity=_SPOT.make_qty(D("0.01")),
                price=_SPOT.make_price(D("50000")),
            )
        )

    kept: dict = {}

    def look(s, _ctx, _bar):
        kept.update({o.side.name: o.status.name for o in s.cache.orders()})

    _sold(tmp_path, "exchange", {0: leave, 3: look})
    assert kept["BUY"] == "CANCELED" and kept["SELL"] != "CANCELED"


@pytest.mark.parametrize("mode", _MODES)
def test_an_ordinary_run_buys_again_after_its_stop(tmp_path, mode) -> None:
    """Its own position ends flat, not short, other coins in the account or not."""
    way_out = (
        {2: lambda s, ctx, _bar: s.close_all_positions_with_fallback(ctx.instrument_id)}
        if mode == "tick"
        else {}
    )
    ran = _run(
        tmp_path,
        mode,
        {0: _enter("8000"), **way_out, 3: _enter("8000")},
        ticks=() if mode == "tick" else ((3, 500, "60000"),),
        coins="0.3",
        kind=_Asked,
    )
    assert len(ran.bought) == 2
    assert ran.strategy.shorts == set()


class _Asked(_Spot):
    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.shorts: set = set()

    def on_order_filled(self, event) -> None:
        super().on_order_filled(event)
        self.shorts.update(self.false_spot_shorts())


@pytest.mark.parametrize("mode", _MODES)
def test_the_next_start_buys_again(tmp_path, mode) -> None:
    """It finds the coins that are left and no position: the engine takes none from a cash
    account. Whoever looked at the account has cancelled the stop."""
    ran = _run(tmp_path, mode, {0: _enter("8000")}, coins="0.24")
    assert len(ran.bought) == 1


class _ByBalance(NautilusStrategyCore):
    """Built on the core class: it sells and buys by what the account holds, on quotes."""

    def __new__(cls, config, _script):
        return super().__new__(cls, config)

    def __init__(self, config, script) -> None:
        super().__init__(config)
        self.script = script
        self.quotes = 0

    def on_start(self) -> None:
        self.subscribe_quotes(_SPOT.id)

    def order(self, side: OrderSide, quantity: str) -> None:
        self.submit_order(
            self.order_factory.market(
                instrument_id=_SPOT.id, order_side=side, quantity=_SPOT.make_qty(D(quantity))
            )
        )

    def on_core_quote_tick(self, _tick) -> None:
        self.quotes += 1
        if self.quotes == 1:
            self.order(OrderSide.SELL, "0.1")
        elif self.quotes == 3:
            self.script(self)

    def on_core_bar(self, _bar) -> None: ...

    def get_indicator_history(self) -> dict[str, object]:
        return {}


@pytest.mark.parametrize(
    ("then", "bought"),
    [
        (lambda s: s.emergency_close(), []),
        (lambda s: s.close_all_positions_with_fallback(_SPOT.id), []),
        (lambda s: s.close_all_positions(_SPOT.id), []),
        (lambda s: s.close_position(s.cache.positions_open()[0]), []),
        # What it buys by itself is an ordinary buy, short or not.
        (lambda s: s.order(OrderSide.BUY, "0.05"), [D("0.05")]),
    ],
    ids=["emergency", "containment", "native, all", "native", "its own buy"],
)
def test_a_strategy_on_the_core_class_closes_nothing_by_buying(tmp_path, then, bought) -> None:
    config = StrategyConfig(strategy_id=StrategyId("ByBalance-000"), order_id_tag="000")
    strategy = _ByBalance(config, then)
    engine = BacktestEngine(
        BacktestEngineConfig(logging=LoggerConfig(bypass_logging=True), run_analysis=False)
    )
    balances = [Money(100_000, _USDT), Money(D("0.3"), _BTC)]
    engine.add_venue(_VENUE, OmsType.NETTING, AccountType.CASH, balances)
    engine.add_instrument(_SPOT)
    engine.add_strategy(strategy)
    price, size = _SPOT.make_price(80_000), _SPOT.make_qty(100)
    ticks = [n * 1_000_000_000 for n in range(1, 8)]
    engine.add_data([QuoteTick(_SPOT.id, price, price, size, size, at, at) for at in ticks])
    try:
        engine.run()
        orders = [o for o in engine.cache.orders() if o.side == OrderSide.BUY]
        assert [o.quantity.as_decimal() for o in orders] == bought
        assert strategy.quotes == 7, "nothing stopped it"
    finally:
        engine.dispose()


# ---- on the harness --------------------------------------------------------------------


def _short(account: str | None = "CASH", mode: SLTPMode = SLTPMode.HYBRID) -> Harness:
    h = Harness(mode=mode)
    h.position.is_long, h.position.is_short, h.position.side = False, True, "SHORT"
    held = NS(as_decimal=lambda: D("5"), as_double=lambda: 5.0)
    if account is None:

        def unreadable(_venue):
            raise RuntimeError("no")

        h.cache.account_for_venue = unreadable
    else:
        h.cache.account_for_venue = lambda _venue: NS(
            account_type=account, balance_free=lambda _c: held, balance_total=lambda _c: held
        )
    return h


def _buy_order(h: Harness) -> NS:
    return h.order(OrderType.MARKET, order_side=OrderSide.BUY, quantity=D("1"))


@pytest.mark.parametrize("account", ["MARGIN", None])
def test_on_a_margin_account_a_short_is_real(account) -> None:
    h = _short(account)
    assert not h._spot_shorts.refuses(_buy_order(h))
    assert h._spot_shorts.report() == ()
    assert h._unprotected._held(h.ctx) is h.position


def test_only_buys_of_that_instrument_are_refused() -> None:
    h = _short()
    assert h._spot_shorts.refuses(_buy_order(h))
    assert not h._spot_shorts.refuses(
        h.order(OrderType.MARKET, order_side=OrderSide.SELL, quantity=D("1"))
    )
    h._contexts["another"] = h.ctx
    assert not h._spot_shorts.refuses(
        h.order(
            OrderType.MARKET, order_side=OrderSide.BUY, quantity=D("1"), instrument_id="ETHUSDT"
        )
    )


def test_it_ends_when_the_engine_shows_none() -> None:
    h = _short()
    assert h._spot_shorts.at(h.instrument.id) is h.position
    h.positions = []
    assert h._spot_shorts.at(h.instrument.id) is None
    assert not h._spot_shorts.refuses(_buy_order(h)) and h._spot_shorts.report() == ()


def test_it_is_said_at_once_and_every_hour() -> None:
    h = _short()
    start = h.now_ns
    said = []
    for minute in range(0, 121):
        h.now_ns = start + minute * 60 * 1_000_000_000
        before = h.log.error.call_count
        h._spot_shorts.at(h.instrument.id)
        if h.log.error.call_count > before:
            said.append(minute)
    assert said == [0, 60, 120] and SAY_EVERY_NS == 3_600 * 1_000_000_000


def test_a_shutdown_waits_for_no_stop_on_it() -> None:
    assert stops_cover_position(_short(), _short().ctx) is True
    h = _short("MARGIN")
    assert stops_cover_position(h, h.ctx) is False


def test_a_start_restores_nothing_for_it() -> None:
    from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler

    h = _short()
    OrderReconciler(h).recover_from_existing_positions()
    assert h.sent == []


def test_a_question_never_fails() -> None:
    s = NS(_spot_shorts=NS(report=lambda: 1 / 0), log=Harness().log)
    assert NautilusTradingStrategy.false_spot_shorts(s) == ()
    assert s.log.error.called


@pytest.mark.parametrize("account", ["CASH", "MARGIN"])
def test_nothing_is_managed_on_it(account) -> None:
    """Neither its break-even, nor an exit on a tick, nor the close before an entry."""
    from custos_toolkit_nautilus.adapter.coordinators import (
        ExecutionCoordinator,
        SignalExecutionCoordinator,
    )

    h = _short(account)
    real = account == "MARGIN"
    h.ctx.position_tracker.record_entry(D("100"), D("1"))
    h._risk_manager.should_move_to_break_even.return_value = True
    h.config.risk.trade.stop_loss.break_even = NS(enabled=True, activation_pct=0.01, offset=0.0)
    h._sltp_coordinator = MagicMock()
    signals = SignalExecutionCoordinator(h)
    signals.manage_positions_for_pair(h.ctx, NS(close=D("90")))
    assert h._sltp_coordinator.move_stop_to_break_even.called is real

    h.ctx.tick_monitor = MagicMock(lacks_atr=False)
    h.ctx.tick_monitor.check.return_value = None
    ExecutionCoordinator(h)._drain_exit_actions(h.ctx, D("90"))
    assert h.ctx.tick_monitor.check.called is real

    signals._close_before_entering = MagicMock()
    buys = NS(direction=SignalDirection.ENTER_LONG, amount=None)
    signals.execute_entry_for_pair(h.ctx, buys, D("1"), NS(close=D("90")))
    assert signals._close_before_entering.called is real


@pytest.mark.parametrize("account", ["CASH", "MARGIN"])
def test_the_sale_that_opened_it_is_not_covered(account) -> None:
    from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler

    h = _short(account)
    sold = NS(client_order_id="O-by-hand", order_side=OrderSide.SELL, last_qty=D("1"))
    OrderReconciler(h).protect_unowned_fill(h.ctx, sold)
    assert bool(h.ctx.unfollowed_fills) is (account == "MARGIN")
