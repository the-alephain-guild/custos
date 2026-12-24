"""Exchange mode: the price a missing stop is placed at.

The position is long 1 at 100 with an ATR of 2 and a stop two ATR away, at 96. No loss may
exceed 5 %, which is 95.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit.risk.orders import OrderPriceCalculator  # noqa: E402
from custos_toolkit.signals.types import Signal  # noqa: E402
from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler  # noqa: E402
from custos_toolkit_nautilus.adapter.orders import StopLossSubmitter  # noqa: E402
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode  # noqa: E402
from nautilus_trader.model import OrderSide, OrderType  # noqa: E402

from tests.toolkit._strategy_harness import Harness  # noqa: E402

D = Decimal


def _held(*, is_long: bool = True, atr: str | None = "2") -> Harness:
    h = Harness(mode=SLTPMode.EXCHANGE)
    h.position.is_long, h.position.is_short = is_long, not is_long
    h._reconciler = OrderReconciler(h)
    _atr(h, atr)
    return h


def _atr(h: Harness, atr: str | None) -> None:
    h.ctx.indicators["atr"].initialized = atr is not None
    h.ctx.indicators["atr"].value = D(atr or "0")


def _enter(h: Harness) -> None:
    signal = Signal.enter_long(price=100.0)
    h._sltp_coordinator.submit_stop_loss(h.ctx, signal, atr=D("2"))
    assert _stops(h) == [D("96")]


def _stops(h: Harness) -> list[Decimal]:
    """Where the stops sent since the last look are."""
    found = [D(str(o.trigger_price)) for o in h.sent if o.order_type is OrderType.STOP_MARKET]
    h.sent.clear()
    return found


def _repaired(h: Harness) -> list[Decimal]:
    h.now_ns += 61_000_000_000
    h._reconciler.ensure_exchange_sl_protection(h.ctx)
    return _stops(h)


def _rest(h: Harness, price: str, quantity: str = "1"):
    return h.order(
        OrderType.STOP_MARKET,
        order_side=OrderSide.SELL if h.position.is_long else OrderSide.BUY,
        quantity=D(quantity),
        trigger_price=D(price),
        reduce_only=True,
    )


def _lose_all(h: Harness) -> None:
    for order in h.orders.values():
        order.is_open, order.is_closed = False, True


def _said(h: Harness, what: str) -> bool:
    return any(what in call.args[0] for call in h.log.error.call_args_list)


def test_it_goes_back_to_where_the_entry_put_it() -> None:
    h = _held()
    _enter(h)
    _lose_all(h)
    _atr(h, "9")
    assert _repaired(h) == [D("96")]
    assert not _said(h, "stop_loss_fallback")


def test_one_the_order_gate_refused_is_placed_again_where_it_was_meant_to_go() -> None:
    h = _held()
    h.submit_order = lambda order: h.sent.append(order) or False
    _enter(h)
    _atr(h, "9")
    _lose_all(h)
    assert _repaired(h) == [D("96")]


def test_after_a_move_to_break_even_it_goes_to_the_entry_price() -> None:
    h = _held()
    _enter(h)
    h._sltp_coordinator.move_stop_to_break_even(h.ctx, h.position, D("100"))
    assert _stops(h) == [D("100")]
    _lose_all(h)
    assert _repaired(h) == [D("100")]


def test_one_taken_up_at_a_start_is_what_the_next_goes_by() -> None:
    h = _held(atr="9")
    _rest(h, "93")
    h._reconciler.recover_from_existing_positions()
    assert _stops(h) == []
    _lose_all(h)
    assert _repaired(h) == [D("93")], "the position's own price, also beyond the loss bound"


@pytest.mark.parametrize(
    ("is_long", "prices", "nearest"),
    [(True, ("97", "95"), "97"), (False, ("103", "105"), "103")],
)
def test_beside_others_it_goes_to_the_one_the_market_reaches_first(
    is_long, prices, nearest
) -> None:
    h = _held(is_long=is_long, atr="9")
    for price in prices:
        _rest(h, price, "0.4")
    h._reconciler.ensure_exchange_sl_protection(h.ctx)
    (sent,) = h.sent
    assert (D(str(sent.trigger_price)), D(str(sent.quantity))) == (D(nearest), D("0.2"))
    assert sent.side is (OrderSide.SELL if is_long else OrderSide.BUY)


@pytest.mark.parametrize(
    ("is_long", "atr", "goes_to"),
    [(True, "2", "96"), (False, "2", "104"), (True, "9", "95"), (False, "9", "105")],
)
def test_one_nobody_knows_of_is_computed_and_held_to_the_loss_bound(is_long, atr, goes_to) -> None:
    h = _held(is_long=is_long, atr=atr)
    assert _repaired(h) == [D(goes_to)]
    assert _said(h, "stop_loss_fallback_atr")
    assert _said(h, "held to the max_loss_pct bound") is (atr == "9")


def test_without_an_atr_it_goes_to_the_loss_bound_and_stays_there() -> None:
    h = _held(is_long=False, atr=None)
    assert _repaired(h) == [D("105")]
    assert _said(h, "stop_loss_fallback_max_loss")
    _atr(h, "1")
    assert _repaired(h) == []


def test_an_entry_without_an_atr_is_not_left_without_a_stop() -> None:
    h = _held(atr=None)
    h._sltp_coordinator.submit_stop_loss(h.ctx, Signal.enter_long(price=100.0))
    assert _stops(h) == [D("95")]


def test_a_fixed_stop_has_its_own_distance() -> None:
    h = _held(atr=None)
    h.config.risk.trade.stop_loss.method = "fixed"
    h._order_calculator.config["stop_loss"] = {"method": "fixed", "fixed": {"value": 0.08}}
    assert _repaired(h) == [D("92")]


def test_where_no_stop_was_configured_none_is_placed() -> None:
    h = _held(atr=None)
    h.config.risk.trade.stop_loss.method = "none"
    calculator = OrderPriceCalculator({"stop_loss": {"method": "none"}})
    h._order_calculator = calculator
    h.ctx.sl_submitter = StopLossSubmitter(h.order_factory, h.cache, h.log, calculator)
    assert _repaired(h) == []


def test_the_price_of_the_position_before_is_not_used() -> None:
    h = _held()
    _rest(h, "93")
    h._reconciler.recover_from_existing_positions()
    _lose_all(h)
    h.position.ts_opened = 7
    assert _repaired(h) == [D("96")]
