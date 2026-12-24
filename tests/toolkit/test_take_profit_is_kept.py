"""The take-profit that rests beside the stop: placed again when it is gone, taken up at a start.

The position is long 1 at 100 with an ATR of 2; the stop is two ATR away and the take-profit
three, at 106.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit.risk.orders import OrderPriceCalculator  # noqa: E402
from custos_toolkit.signals.types import Signal, SignalDirection  # noqa: E402
from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler  # noqa: E402
from custos_toolkit_nautilus.adapter.coordinators.take_profits import (  # noqa: E402
    MAX_REFUSALS,
    REPAIR_INTERVAL_NS,
)
from custos_toolkit_nautilus.adapter.orders import (  # noqa: E402
    StopLossSubmitter,
    TakeProfitSubmitter,
)
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode  # noqa: E402
from nautilus_trader.model import OrderSide, OrderType  # noqa: E402

from tests.toolkit._strategy_harness import Harness  # noqa: E402
from tests.toolkit.test_protective_slots_on_engine import (  # noqa: E402
    _config,
    _enter,
    _market_data,
    _Scripted,
)

D = Decimal


def _held(*, account: str = "MARGIN", method: str = "atr") -> Harness:
    h = Harness(mode=SLTPMode.EXCHANGE)
    h.cache.account_for_venue = lambda _venue: NS(account_type=account)
    h.config.risk.trade.take_profit = NS(method=method, scaled=None)
    calculator = OrderPriceCalculator(
        {
            "stop_loss": {"method": "atr", "atr": {"multiplier": 2}},
            "take_profit": {"method": method, "atr": {"multiplier": 3}},
        }
    )
    h._order_calculator = calculator
    h.ctx.sl_submitter = StopLossSubmitter(h.order_factory, h.cache, h.log, calculator)
    h.ctx.tp_submitter = TakeProfitSubmitter(h.order_factory, h.cache, h.log, calculator)
    h._reconciler = OrderReconciler(h)
    h.dispatched = True

    def submit(order) -> bool:
        h.sent.append(order)
        if not h.dispatched:
            del h.orders[order.client_order_id]
        return h.dispatched

    h.submit_order = submit
    return h


def _rest(h: Harness, kind=OrderType.LIMIT, *, quantity="1", price="104", order_id=None):
    where = {"price": D(price)} if kind is OrderType.LIMIT else {"trigger_price": D("96")}
    return h.order(
        kind,
        client_order_id=order_id or h.order_factory.generate_client_order_id(),
        order_side=OrderSide.SELL,
        quantity=D(quantity),
        reduce_only=True,
        **where,
    )


def _placed(h: Harness) -> list[tuple[Decimal, Decimal]]:
    """The take-profits sent since the last look: price and quantity."""
    found = [(D(str(o.price)), o.quantity) for o in h.sent if o.order_type is OrderType.LIMIT]
    h.sent.clear()
    return [(price, D(str(quantity))) for price, quantity in found]


def _bar(h: Harness, *, later: int = REPAIR_INTERVAL_NS) -> list[tuple[Decimal, Decimal]]:
    h.now_ns += later
    h._take_profits.maintain(h.ctx)
    return _placed(h)


def _end(order) -> None:
    order.is_open, order.is_closed = False, True


def _reject(h: Harness, reason: str = "-2010: would exceed a limit", *, denied=False) -> None:
    """The venue refuses the take-profit that was sent last, or the engine denies it."""
    order_id = h.ctx.order_tracker.tp_order_ids[-1]
    _end(h.orders[order_id])
    settle = h._reconciler.handle_order_denied if denied else h._reconciler.handle_order_rejected
    settle(NS(instrument_id=h.instrument.id, client_order_id=order_id, reason=reason))


def _filled_entry(h: Harness) -> None:
    signal = Signal(direction=SignalDirection.ENTER_LONG, price=D("100"))
    h._sltp_coordinator.submit_take_profit(h.ctx, signal, quantity=D("1"), atr=D("2"))
    assert _placed(h) == [(D("106"), D("1"))]


def test_what_the_venue_refused_is_placed_again_at_the_price_it_had() -> None:
    h = _held()
    _filled_entry(h)
    _reject(h)
    h.ctx.indicators["atr"].value = D("9")
    assert _bar(h) == [(D("106"), D("1"))]
    assert _bar(h) == []


def test_what_the_order_gate_refused_is_not_taken_for_a_resting_order() -> None:
    h = _held()
    h.dispatched, h.ctx.active_signal_id = False, "signal"
    for _ in range(MAX_REFUSALS + 2):
        assert _bar(h) == [(D("106"), D("1"))]
        assert (h.ctx.order_tracker.tp_order_ids, h._order_signal_map) == ([], {})
    h.dispatched = True
    assert _bar(h) == [(D("106"), D("1"))]
    assert len(h.ctx.order_tracker.tp_order_ids) == 1


def test_a_level_the_order_gate_refused_is_not_taken_for_a_resting_order() -> None:
    h = _held()
    h.dispatched, h.ctx.active_signal_id = False, "signal"
    level = NS(target_pct=0.02, exit_pct=0.5)
    levels = NS(levels=2, level_1=level, level_2=NS(target_pct=0.04, exit_pct=0.5), level_3=level)
    h.config.risk.trade.take_profit = NS(method="scaled", scaled=levels)
    signal = Signal(direction=SignalDirection.ENTER_LONG, price=D("100"))
    h._sltp_coordinator.submit_take_profit(h.ctx, signal)
    assert [price for price, _ in _placed(h)] == [D("102"), D("104")]
    assert (h.ctx.order_tracker.tp_order_ids, h._order_signal_map) == ([], {})


def test_a_shutdown_does_not_count_a_take_profit_among_its_repairs() -> None:
    h = _held()
    h._shutdown_repair = NS(before_submit=None, after_submit=None)
    assert _bar(h) == [(D("106"), D("1"))]


def test_one_on_its_way_is_not_sent_twice() -> None:
    h = _held()
    _bar(h)
    order_id = h.ctx.order_tracker.tp_order_ids[0]
    del h.orders[order_id]  # the cache does not show it yet
    assert _bar(h) == []


@pytest.mark.parametrize("start", ["recover", "bar"])
def test_one_that_rests_after_a_restart_is_taken_up_whatever_its_price(start) -> None:
    h = _held()
    _rest(h, OrderType.STOP_MARKET)
    rested = _rest(h, price="104")
    if start == "recover":
        h._reconciler.recover_from_existing_positions()
        assert _placed(h) == []
    assert _bar(h) == []
    assert h.ctx.order_tracker.tp_order_ids == [rested.client_order_id]
    _end(rested)
    assert _bar(h) == [(D("104"), D("1"))]


def test_a_start_that_finds_only_the_stop_places_the_take_profit() -> None:
    h = _held()
    stop = _rest(h, OrderType.STOP_MARKET)
    h._reconciler.recover_from_existing_positions()
    assert _placed(h) == [(D("106"), D("1"))]
    assert h.ctx.order_tracker.sl_order_ids == [stop.client_order_id]


def test_only_what_is_missing_is_placed() -> None:
    h = _held()
    rested = _rest(h)
    assert _bar(h) == []
    h.position.quantity = D("0.6")  # 0.4 of it was taken
    rested.leaves_qty = D("0.6")
    assert _bar(h) == []
    rested.leaves_qty = D("0.25")
    assert _bar(h) == [(D("104"), D("0.35"))]


def test_one_whose_cancel_is_under_way_covers_nothing_and_is_not_taken_up() -> None:
    h = _held()
    _rest(h).is_pending_cancel = True
    assert _bar(h) == [(D("106"), D("1"))]


def test_one_placed_by_hand_is_left_alone() -> None:
    h = _held()
    by_hand = _rest(h, order_id="web_1a2b3c")
    assert _bar(h) == [(D("106"), D("1"))]
    assert by_hand.client_order_id not in h.ctx.order_tracker.tp_order_ids


def test_the_first_try_comes_at_once_and_the_next_a_minute_later() -> None:
    h = _held()
    assert len(_bar(h, later=1)) == 1
    _reject(h)
    assert _bar(h, later=REPAIR_INTERVAL_NS - 1) == []
    assert len(_bar(h, later=1)) == 1


@pytest.mark.parametrize("denied", [False, True])
def test_five_refusals_in_a_row_end_it_and_leave_the_stop_repair_alone(denied) -> None:
    h = _held()
    for _ in range(MAX_REFUSALS):
        assert len(_bar(h)) == 1
        _reject(h, denied=denied)
    assert _bar(h) == []
    given_up = [c.args[0] for c in h.log.error.call_args_list if "given_up" in c.args[0]]
    assert len(given_up) == 1
    h._reconciler.ensure_exchange_sl_protection(h.ctx)
    assert [o.order_type for o in h.sent] == [OrderType.STOP_MARKET]


def test_the_stop_repair_does_not_wait_for_the_take_profit() -> None:
    h = _held()
    stop = _rest(h, OrderType.STOP_MARKET)
    h._reconciler.ensure_exchange_sl_protection(h.ctx)
    assert len(_bar(h)) == 1
    _end(stop)
    h.now_ns += 1
    h._reconciler.ensure_exchange_sl_protection(h.ctx)
    assert [o.order_type for o in h.sent] == [OrderType.STOP_MARKET]


def test_an_overloaded_venue_does_not_count_against_it() -> None:
    h = _held()
    for _ in range(MAX_REFUSALS + 2):
        assert len(_bar(h)) == 1
        _reject(h, "-1003: too many requests")


def test_one_the_venue_took_ends_the_count() -> None:
    h = _held()
    for _ in range(3):
        for _ in range(MAX_REFUSALS - 1):
            assert len(_bar(h)) == 1
            _reject(h)
        assert len(_bar(h)) == 1
        assert _bar(h) == []
        _end(h.orders[h.ctx.order_tracker.tp_order_ids[0]])


def test_one_on_its_way_does_not_end_the_count() -> None:
    h = _held()
    for _ in range(MAX_REFUSALS):
        assert len(_bar(h)) == 1
        order = h.orders[h.ctx.order_tracker.tp_order_ids[0]]
        order.is_open = False
        assert _bar(h) == []
        _reject(h)
    assert _bar(h) == []


def test_a_new_position_starts_anew() -> None:
    h = _held()
    _rest(h, price="104")
    _bar(h)
    for _ in range(MAX_REFUSALS):
        _reject(h)
        _bar(h)
    h.position.ts_opened = 5
    h.ctx.order_tracker.clear()
    assert _bar(h) == [(D("106"), D("1"))]


def _under_way(h: Harness) -> None:
    h.ctx.order_tracker.mark_closing(h.now_ns, 10 * REPAIR_INTERVAL_NS)


def _refused(h: Harness) -> None:
    h.ctx.order_tracker.record_close_reject()


def _reversal(h: Harness) -> None:
    h.ctx.entry_after_close = NS()


def _dust(h: Harness) -> None:
    h.position.quantity = D("0.0001")


@pytest.mark.parametrize("why", [_under_way, _refused, _reversal, _dust])
def test_it_gives_way(why) -> None:
    h = _held()
    why(h)
    assert _bar(h) == []


@pytest.mark.parametrize(
    ("account", "method"), [("CASH", "atr"), ("MARGIN", "scaled"), ("MARGIN", "none")]
)
def test_what_cannot_be_placed_again_is_still_taken_up(account, method) -> None:
    h = _held(account=account, method=method)
    assert _bar(h) == []
    rested = _rest(h, quantity="0.4")
    assert _bar(h) == []
    assert h.ctx.order_tracker.tp_order_ids == [rested.client_order_id]


@pytest.mark.parametrize("mode", [SLTPMode.HYBRID, SLTPMode.TICK, SLTPMode.STRATEGY])
def test_other_modes_rest_no_take_profit(mode) -> None:
    h = _held()
    h._mode = mode
    assert _bar(h) == []


def test_without_an_atr_it_waits_for_one() -> None:
    h = _held()
    h.ctx.indicators["atr"].initialized = False
    assert _bar(h) == []
    h.ctx.indicators["atr"].initialized = True
    assert _bar(h) == [(D("106"), D("1"))]


def _cancel_take_profit(s, ctx, _bar) -> None:
    (order,) = [o for o in s.cache.orders_open() if o.order_type.name == "LIMIT"]
    s.cancel_order(order)


def test_on_the_simulated_exchange_a_lost_one_comes_back_and_takes_the_profit(tmp_path) -> None:
    from custos_toolkit.config import load_config
    from custos_toolkit_nautilus.adapter.trading_config import (
        NautilusTradingStrategyConfig,
        build_nautilus_base_config,
    )
    from nautilus_trader.backtest import BacktestEngine
    from nautilus_trader.config import BacktestEngineConfig, LoggerConfig
    from nautilus_trader.model import AccountType, Money, OmsType

    from tests.toolkit.test_protective_slots_on_engine import _INSTRUMENT, _USDT, _VENUE

    _config(tmp_path)
    path = tmp_path / "config.yaml"
    path.write_text(path.read_text("utf-8").replace("value: strategy", "value: exchange"))
    config = NautilusTradingStrategyConfig(**build_nautilus_base_config(load_config(path)))
    strategy = _Scripted(config, {0: _enter("8000"), 1: _cancel_take_profit}, {})
    flat = ("80000", "80100", "79900", "80000")
    up = ("80000", "83300", "80000", "83300")
    engine = BacktestEngine(
        BacktestEngineConfig(logging=LoggerConfig(bypass_logging=True), run_analysis=False)
    )
    engine.add_venue(
        _VENUE,
        OmsType.NETTING,
        AccountType.MARGIN,
        base_currency=_USDT,
        starting_balances=[Money(1_000_000, _USDT)],
    )
    engine.add_instrument(_INSTRUMENT)
    engine.add_strategy(strategy)
    engine.add_data(_market_data(strategy, [flat, flat, flat, flat, up, up]))
    try:
        engine.run()
        orders = sorted(engine.cache.orders(), key=lambda o: o.ts_init)
        taken = [(str(o.price), o.status.name) for o in orders if o.order_type.name == "LIMIT"]
        assert taken == [("83200.0", "CANCELED"), ("83200.0", "FILLED")]
        assert engine.cache.positions_open() == []
        assert engine.cache.orders_open() == []
    finally:
        engine.dispose()
