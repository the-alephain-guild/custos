"""Delayed and synchronous reports for tick-driven scaled exits."""

from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler, TradeEventHandler
from custos_toolkit_nautilus.adapter.protective_replacement import RunDeclaration
from custos_toolkit_nautilus.adapter.scaled_exit_ladder import TakeProfitLevelState as Level
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode
from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy
from nautilus_trader.model import AccountType, OrderSide, OrderType

from tests.toolkit._strategy_harness import Harness, scaled_monitor


def _live(shares=(".5", ".5")):
    monitor = scaled_monitor(len(shares), shares)
    monitor.init_position(D("100"), True, quantity=D("1"))
    h = Harness(mode=SLTPMode.HYBRID, monitor=monitor)
    h.run_declaration = RunDeclaration.of("live")
    h._trade_event_handler = TradeEventHandler(h)
    h.cache.account_for_venue = lambda venue: NS(account_type=AccountType.MARGIN)
    stop = h.order(
        OrderType.STOP_MARKET,
        order_side=OrderSide.SELL,
        reduce_only=True,
        quantity=D("1"),
        trigger_price=D("95"),
    )
    h.ctx.order_tracker.add_exchange_sl_order(stop.client_order_id, D("1"))
    return h


def _event(order):
    return NS(
        client_order_id=order.client_order_id,
        instrument_id=order.instrument_id,
        order_side=order.side,
        reason="terminal",
    )


def _fill(h, order, amount):
    event = _event(order)
    event.last_qty, event.last_px = D(amount), D("110")
    TradeEventHandler(h).handle_order_filled(event)


def _end(order):
    order.is_open, order.is_closed = False, True


def _amounts(h):
    return [D(str(order.quantity)) for order in h.sent]


@pytest.mark.parametrize("shares", [(".5", ".5"), (".2", ".3", ".5"), (".2", ".3")])
def test_gap_does_not_sell_the_unanswered_lots_again(shares):
    h = _live(shares)
    h.tick("110")
    assert _amounts(h) == list(map(D, shares))
    assert all(order.is_reduce_only for order in h.sent) and not h.cancelled
    for order in reversed(h.sent):
        _end(order)
        _fill(h, order, str(order.quantity))
    h.tick("110")
    assert len(h.sent) == len(shares)
    for num in range(1, len(shares) + 1):
        assert h.ctx.tick_monitor.level_state(num) is Level.COMPLETED


def test_partial_then_another_target_reserves_only_the_unfilled_part():
    h = _live()
    h.tick("103")
    (first,) = h.sent
    _fill(h, first, ".2")
    h.position.quantity = D(".8")
    h.tick("105")
    assert _amounts(h) == [D(".5"), D(".5")]
    _end(first)
    TradeEventHandler(h).handle_order_canceled(_event(first))
    h.tick("105")
    assert _amounts(h) == [D(".5"), D(".5"), D(".3")]
    assert not h.cancelled


@pytest.mark.parametrize("queue", ["open", "inflight", "emulated", "cooldown"])
def test_competing_close_holds_levels_without_spending_them(queue):
    h = _live()
    if queue == "cooldown":
        h.ctx.order_tracker.set_close_cooldown(h.now_ns, 5_000_000_000)
    else:
        order = h.order(
            OrderType.MARKET, order_side=OrderSide.SELL, quantity=D("1"), reduce_only=True
        )
        if queue != "open":
            order.is_open = False
            setattr(h.cache, "orders_" + queue, lambda **kw: [order])
    h.tick("110")
    assert not h.sent and not h.cancelled
    assert h.ctx.tick_monitor.level_state(1) is Level.ARMED
    if queue != "cooldown":
        _end(order)
    h.advance(6)
    h.tick("110")
    assert _amounts(h) == [D(".5"), D(".5")]


@pytest.mark.parametrize("result", ["filled", "denied", "refused", "withheld", "expired"])
def test_a_terminal_answer_during_or_after_dispatch_cannot_strand_a_level(result):
    h = _live()
    monitor = h.ctx.tick_monitor

    def submit(order):
        h.sent.append(order)
        _end(order)
        if result == "filled":
            _fill(h, order, ".5")
        elif result == "denied":
            OrderReconciler(h).handle_order_denied(_event(order))
        elif result == "refused":
            return False

    h.submit_order = submit
    h.tick("103")
    (first,) = h.sent
    if result == "withheld":
        OrderReconciler(h).settle_withheld(h.ctx, first)
    if result == "expired":
        NautilusTradingStrategy.on_order_expired(h, _event(first))
    assert monitor.level_state(1) is (Level.COMPLETED if result == "filled" else Level.ARMED)
    assert not monitor.carries_level_order(first.client_order_id)
    assert first.client_order_id not in h.ctx.order_tracker.tp_order_ids
    assert not h.cancelled and not h.ctx.order_tracker.close_reject_count
    h.tick("103")
    assert len(h.sent) == (1 if result == "filled" else 2)


@pytest.mark.parametrize("terminal", ["cancel", "expire"])
@pytest.mark.parametrize("already_reported", ["0", ".1", ".3"])
def test_terminal_before_the_last_fill_retries_only_the_confirmed_remainder(
    terminal, already_reported
):
    h = _live()
    h.tick("103")
    (order,) = h.sent
    if D(already_reported):
        _fill(h, order, already_reported)
    order.filled_qty = D(".3")
    order.leaves_qty = D(".2")
    h.position.quantity = D(".7")
    _end(order)
    if terminal == "cancel":
        TradeEventHandler(h).handle_order_canceled(_event(order))
    else:
        NautilusTradingStrategy.on_order_expired(h, _event(order))
    h.tick("103")
    assert _amounts(h) == [D(".5"), D(".2")]
    if D(already_reported) < D(".3"):
        _fill(h, order, D(".3") - D(already_reported))
    h.tick("105")
    assert _amounts(h) == [D(".5"), D(".2"), D(".5")]
    assert not h.cancelled


@pytest.mark.parametrize("base", [".001", ".003", ".005"])
def test_a_half_step_never_rounds_up_and_the_last_tier_can_take_the_remainder(base):
    h = _live()
    h.position.quantity = D(base)
    h.ctx.tick_monitor.init_position(D("100"), True, quantity=D(base))
    h.tick("103")
    assert sum(_amounts(h)) <= D(base) / 2
    h.tick("105")
    assert sum(_amounts(h)) == D(base)
    assert not h.cancelled


def test_plan_smaller_than_the_position_does_not_take_a_whole_extra_step():
    h = _live((".25", ".25"))
    h.position.quantity = D(".003")
    h.ctx.tick_monitor.init_position(D("100"), True, quantity=D(".003"))
    h.tick("105")
    assert _amounts(h) == [D(".001")]


@pytest.mark.parametrize("held", [False, True])
def test_throwing_submission_retries_only_a_lot_that_never_reached_the_engine(held):
    h = _live()

    def fail(order):
        if not held:
            h.orders.pop(order.client_order_id)
        raise RuntimeError("transport")

    h.submit_order = fail
    if held:
        with pytest.raises(RuntimeError, match="transport"):
            h.tick("103")
    else:
        h.tick("103")
    h.submit_order = h.sent.append
    h.tick("103")
    assert _amounts(h) == ([] if held else [D(".5")])
    assert not h.cancelled


def test_unreadable_submission_is_not_retried_until_the_cache_can_rule_it_out():
    h = _live()

    def missing(*args):
        raise RuntimeError("cache")

    def fail(order):
        h.cache.order = missing
        h.orders.pop(order.client_order_id)
        raise RuntimeError("transport")

    h.submit_order = fail
    with pytest.raises(RuntimeError, match="transport"):
        h.tick("103")
    h.submit_order = h.sent.append
    h.tick("103")
    assert h.sent == []
    h.cache.order = h.orders.get
    h.tick("103")
    assert _amounts(h) == [D(".5")]
