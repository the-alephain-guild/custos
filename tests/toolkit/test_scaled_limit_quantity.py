"""Actual Nautilus quantities for staggered limit orders and their tick equivalents."""

from decimal import Decimal as D
from types import SimpleNamespace

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit.signals.types import Signal
from custos_toolkit_nautilus.adapter.config.risk import (
    ScaledTakeProfitConfig,
    ScaledTakeProfitLevelConfig,
)
from custos_toolkit_nautilus.adapter.coordinators import TradeEventHandler
from custos_toolkit_nautilus.adapter.orders import TakeProfitSubmitter
from custos_toolkit_nautilus.adapter.protective_replacement import RunDeclaration
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode
from nautilus_trader.model import AccountType, OrderSide, OrderType, Quantity

from tests.toolkit._strategy_harness import Harness, scaled_monitor


def _venue(h, step, minimum, *, cash=False):
    inst = h.instrument
    h.cache.account_for_venue = lambda _: SimpleNamespace(
        account_type=AccountType.CASH if cash else AccountType.MARGIN
    )
    h.cache.instrument = lambda _: SimpleNamespace(
        price_increment=inst.price_increment,
        price_precision=inst.price_precision,
        size_increment=Quantity.from_str(step),
        min_quantity=Quantity.from_str(minimum) if minimum else None,
        min_notional=None,
        make_qty=inst.make_qty,
    )


def _limits(size, shares, *, long=True, cash=False, quantity=None, step="0.001", minimum=None):
    h = Harness()
    _venue(h, step, minimum, cash=cash)
    h.position.quantity = D(size)
    signal = Signal.enter_long(price=100.0) if long else Signal.enter_short(price=100.0)
    levels = {
        f"level_{i}": ScaledTakeProfitLevelConfig(target_pct=i * 0.02, exit_pct=float(share))
        for i, share in enumerate(shares, 1)
    }
    orders = TakeProfitSubmitter(
        h.order_factory, h.cache, h.log, h._order_calculator
    ).create_scaled_orders(
        h.instrument.id,
        signal,
        D("100"),
        h.position,
        ScaledTakeProfitConfig(levels=len(shares), **levels),
        tags=["signal_id:scaled"],
        quantity=quantity,
    )
    for order in orders:
        assert order.side == (OrderSide.SELL if long else OrderSide.BUY)
        assert order.is_reduce_only is (not cash)
        assert order.tags == ["signal_id:scaled"]
    return [(D(str(order.price)), D(str(order.quantity))) for order in orders]


@pytest.mark.parametrize("long", [True, False])
@pytest.mark.parametrize(
    ("size", "shares", "expected"),
    [
        (".001", (".5", ".5"), [(2, ".001")]),
        (".003", (".5", ".5"), [(1, ".001"), (2, ".002")]),
        (".005", (".33", ".33", ".34"), [(1, ".001"), (2, ".001"), (3, ".003")]),
        (".003", (".25", ".25"), [(2, ".001")]),
        (".001", (".25", ".25"), []),
        (".010", (".5", ".5", "1"), [(1, ".005"), (2, ".005")]),
    ],
)
def test_limits_never_exceed_the_plan_or_the_position(long, size, shares, expected):
    orders = _limits(size, shares, long=long)
    assert orders == [(D(100 + level * (2 if long else -2)), D(qty)) for level, qty in expected]


def test_limit_uses_the_fill_quantity_and_the_venue_step_not_just_precision():
    assert _limits("1", (".5", ".5"), quantity=D(".015"), step="0.005") == [
        (D("102"), D(".005")),
        (D("104"), D(".010")),
    ]


def test_cash_orders_stay_plain_and_never_reserve_more_than_the_fill():
    assert _limits("1", (".5", ".5"), cash=True, quantity=D(".003")) == [
        (D("102"), D(".001")),
        (D("104"), D(".002")),
    ]


@pytest.mark.parametrize("minimum", ["0.002", "0.003"])
def test_minimum_above_step_is_respected_on_both_paths(minimum):
    shares = (".5", ".5")
    h = Harness(monitor=scaled_monitor(2, shares))
    h.run_declaration = RunDeclaration.of("live")
    _venue(h, "0.001", minimum)
    h.position.quantity = D(".003")
    h.ctx.tick_monitor.init_position(D(100), True, quantity=h.position.quantity)
    h.tick("103")
    assert not h.sent
    h.tick("105")
    assert [D(str(order.quantity)) for order in h.sent] == [D(".003")]
    assert _limits(".003", shares, minimum=minimum) == [(D("104"), D(".003"))]


def test_partial_fill_callbacks_only_add_limits_and_stops_for_the_new_lot():
    h = Harness(mode=SLTPMode.EXCHANGE)
    h.run_declaration = RunDeclaration.of("live")
    h.cache.account_for_venue = lambda _: SimpleNamespace(account_type=AccountType.MARGIN)
    tp = h.config.risk.trade.take_profit
    tp.method = "scaled"
    tp.scaled = ScaledTakeProfitConfig(
        levels=2,
        level_1=ScaledTakeProfitLevelConfig(target_pct=0.02, exit_pct=0.5),
        level_2=ScaledTakeProfitLevelConfig(target_pct=0.04, exit_pct=0.5),
    )
    entry = h.order(OrderType.LIMIT, quantity=Quantity.from_str("0.004"), order_side=OrderSide.BUY)
    h.ctx.order_tracker.set_entry_order(entry.client_order_id, 1, order_quantity=D(".004"))
    h.ctx.position_tracker.set_pending_signal(Signal.enter_long(price=100.0), D("2"))
    handler = TradeEventHandler(h)
    for lot, cumulative in [(".003", ".003"), (".001", ".004")]:
        h.position.quantity = D(cumulative)
        entry.is_closed = cumulative == ".004"
        entry.is_open = not entry.is_closed
        handler.handle_order_filled(
            SimpleNamespace(
                instrument_id=h.instrument.id,
                client_order_id=entry.client_order_id,
                order_side=OrderSide.BUY,
                last_qty=D(lot),
                last_px=D(100),
            )
        )
        for kind in (OrderType.LIMIT, OrderType.STOP_MARKET):
            assert sum(D(str(o.quantity)) for o in h.sent if o.order_type == kind) == D(cumulative)
        assert all(o.side == OrderSide.SELL and o.is_reduce_only for o in h.sent)
        assert not h.cancelled
    assert len(h.ctx.order_tracker.tp_order_ids) == 3
    assert len(h.ctx.order_tracker.sl_order_ids) == 2


@pytest.mark.parametrize("shares", [(".33", ".33", ".34"), (".5", ".5"), (".25", ".25")])
def test_limit_and_tick_quantities_agree_across_small_lots(shares):
    step = D(".001")
    for units in range(1, 18):
        size = step * units
        limits = _limits(size, shares)
        h = Harness(mode=SLTPMode.HYBRID, monitor=scaled_monitor(len(shares), shares))
        h.run_declaration = RunDeclaration.of("live")
        _venue(h, "0.001", None)
        h.position.quantity = size
        h.ctx.tick_monitor.init_position(D(100), True, quantity=size)
        h.tick("110")
        assert [D(str(o.quantity)) for o in h.sent] == [quantity for _, quantity in limits]
        assert sum(qty for _, qty in limits) == (size * sum(map(D, shares)) // step) * step
