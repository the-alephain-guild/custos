"""What a start does with an entry order, or a position, an earlier run left behind.

An upgrade is a restart: the tracker is empty, and what the venue still holds arrives from
reconciliation with none of what the earlier process knew about it.
"""

from __future__ import annotations

from decimal import Decimal
from hashlib import md5
from types import SimpleNamespace as NS
from uuid import UUID

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit.signals.types import Signal, SignalDirection  # noqa: E402
from custos_toolkit_nautilus.adapter.coordinators import (  # noqa: E402
    OrderReconciler,
    SignalExecutionCoordinator,
    TradeEventHandler,
)
from custos_toolkit_nautilus.adapter.coordinators.entry_reservation import (  # noqa: E402
    clear_settled_orders,
)
from custos_toolkit_nautilus.adapter.entry_order_ids import new_entry_order_id  # noqa: E402
from custos_toolkit_nautilus.adapter.orders import NativeTrailingStopSubmitter  # noqa: E402
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode  # noqa: E402
from custos_toolkit_nautilus.adapter.tick_monitor import TickMonitorManager  # noqa: E402
from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy  # noqa: E402
from nautilus_trader.model import ClientOrderId, OrderSide, OrderType, StrategyId  # noqa: E402

from tests.toolkit._strategy_harness import Harness  # noqa: E402

D = Decimal
_MODES = [SLTPMode.EXCHANGE, SLTPMode.HYBRID, SLTPMode.NATIVE_TRAILING, SLTPMode.TICK]


def _id(name: str) -> ClientOrderId:
    """The id this deployment gave the entry a test calls ``name``."""
    factory = NS(
        trader_id="CUSTOS-harness",
        generate_client_order_id=lambda: UUID(md5(name.encode()).hexdigest(), version=4).hex,
    )
    return new_entry_order_id(factory)


def _started(mode: SLTPMode = SLTPMode.EXCHANGE, *, held: str | None = None) -> Harness:
    monitor = (
        TickMonitorManager(mode="tick", tp_method="fixed", tp_fixed_pct=D("0.02"))
        if mode.uses_tick_monitor
        else None
    )
    h = Harness(mode=mode, monitor=monitor)
    h.flat()
    h.cache.account_for_venue = lambda _venue: NS(account_type="MARGIN")
    h.config.risk.trade.max_loss_pct = D("0.05")
    h.config.risk.trade.stop_loss = NS(
        method="atr",
        trailing=NS(trailing_pct=D("0.01"), activation_pct=D("0.01"), trigger_price_type="last"),
    )
    h.order_factory.trailing_stop_market = lambda **kw: h.order(
        OrderType.TRAILING_STOP_MARKET, **kw
    )
    h.ctx.native_trailing_submitter = NativeTrailingStopSubmitter(h.order_factory, h.cache, h.log)
    h._reconciler = OrderReconciler(h)
    if held is not None:
        _hold(h, held)
    return h


def _hold(h: Harness, quantity: str, *, is_long: bool = True) -> None:
    h.position.quantity = D(quantity)
    h.position.is_long, h.position.is_short = is_long, not is_long
    h.positions = [h.position]


def _entry(
    h: Harness,
    name: str,
    quantity: str,
    *,
    side=OrderSide.BUY,
    at: int = 0,
    filled="0",
    order_id=None,
):
    order = h.order(
        OrderType.LIMIT,
        client_order_id=_id(name) if order_id is None else order_id,
        order_side=side,
        quantity=D(quantity),
        price=D("100"),
    )
    order.ts_init, order.filled_qty = at, D(filled)
    order.leaves_qty = D(quantity) - D(filled)
    return order


def _fill(h: Harness, order, quantity: str, held: str) -> None:
    order.filled_qty += D(quantity)
    order.leaves_qty -= D(quantity)
    order.is_closed = order.leaves_qty == 0
    order.is_open = not order.is_closed
    _hold(h, held)
    TradeEventHandler(h).handle_order_filled(
        NS(
            instrument_id=h.instrument.id,
            client_order_id=order.client_order_id,
            order_side=order.side,
            last_qty=D(quantity),
            last_px=D("100"),
            ts_event=h.now_ns,
        )
    )


def _covered(h: Harness) -> list[Decimal]:
    return [
        order.quantity
        for order in h.sent
        if order.order_type in (OrderType.STOP_MARKET, OrderType.TRAILING_STOP_MARKET)
    ]


def _errors(h: Harness) -> list[str]:
    return [call.args[0] for call in h.log.error.call_args_list]


def _try_to_enter(h: Harness):
    signal = Signal(direction=SignalDirection.ENTER_LONG, price=D("100"))
    h.sent.clear()
    SignalExecutionCoordinator(h).execute_entry_for_pair(
        h.ctx, signal, D("100"), NS(close=D("100"))
    )
    return h.sent


@pytest.mark.parametrize("mode", _MODES)
def test_the_entry_left_resting_is_followed_and_its_fills_are_protected(mode) -> None:
    h = _started(mode)
    entry = _entry(h, "entry-1", "3")
    h._reconciler.recover_from_existing_positions()
    assert h.ctx.order_tracker.entry_order_id == _id("entry-1")
    assert _errors(h) == []

    _fill(h, entry, "1", held="1")
    assert _covered(h) == ([D("1")] if mode is not SLTPMode.TICK else [])
    assert h.ctx.tick_monitor is None or h.ctx.tick_monitor.is_active
    _fill(h, entry, "2", held="3")
    assert _covered(h) == ([D("1"), D("2")] if mode is not SLTPMode.TICK else [])
    assert h.ctx.order_tracker.entry_order_id is None


def test_the_next_entry_withdraws_the_one_left_resting_first() -> None:
    h = _started()
    _entry(h, "entry-1", "3")
    h._reconciler.recover_from_existing_positions()
    assert _try_to_enter(h) == []
    assert h.cancelled == [_id("entry-1")]


def test_an_entry_the_venue_has_not_answered_is_followed_too() -> None:
    h = _started()
    entry = _entry(h, "entry-1", "3")
    entry.is_open, entry.is_inflight = False, True
    h.cache.orders_inflight = lambda **_kw: [entry]
    h._reconciler.recover_from_existing_positions()
    assert _try_to_enter(h) == [] and h.cancelled == []


def test_an_entry_filled_in_part_keeps_one_cover_for_each_lot() -> None:
    h = _started(held="1")
    entry = _entry(h, "entry-1", "3", filled="1")
    h._reconciler.recover_from_existing_positions()
    assert _covered(h) == [D("1")], "the position it had opened"
    _fill(h, entry, "2", held="3")
    assert _covered(h) == [D("1"), D("2")]


def test_a_reversal_left_resting_covers_only_what_it_opens() -> None:
    h = _started(held="1")
    entry = _entry(h, "reversal", "3", side=OrderSide.SELL)
    h._reconciler.recover_from_existing_positions()
    assert h.ctx.order_tracker.entry_side == -1
    h.sent.clear()
    entry.filled_qty, entry.leaves_qty, entry.is_open, entry.is_closed = D("3"), D("0"), False, True
    _hold(h, "2", is_long=False)
    TradeEventHandler(h).handle_order_filled(
        NS(
            instrument_id=h.instrument.id,
            client_order_id=_id("reversal"),
            order_side=OrderSide.SELL,
            last_qty=D("3"),
            last_px=D("100"),
            ts_event=h.now_ns,
        )
    )
    assert _covered(h) == [D("2")]


@pytest.mark.parametrize("mode", _MODES)
def test_of_two_left_resting_one_is_followed_and_the_other_holds_entries_back(mode) -> None:
    """What the defect this fixes could leave behind: the same entry twice."""
    h = _started(mode)
    older, newer = _entry(h, "entry-1", "3", at=1), _entry(h, "entry-2", "3", at=2)
    h._reconciler.recover_from_existing_positions()
    assert h.ctx.order_tracker.entry_order_id == _id("entry-2")
    (said,) = _errors(h)
    assert str(_id("entry-1")) in said and "cancel it at the venue" in said
    unowned = NautilusTradingStrategy.unowned_entry_orders
    assert unowned(h) == [older]

    # The other one's fill is covered in the fill, though no signal of this run is behind it.
    _fill(h, older, "3", held="3")
    assert _covered(h) == ([D("3")] if mode is not SLTPMode.TICK else [])
    assert h.ctx.tick_monitor is None or h.ctx.tick_monitor.is_active
    assert unowned(h) == []
    # And so is the one that is followed.
    _fill(h, newer, "3", held="6")
    assert _covered(h) == ([D("3"), D("3")] if mode is not SLTPMode.TICK else [])


def test_no_entry_goes_out_beside_one_that_is_not_followed() -> None:
    h = _started()
    older, newer = _entry(h, "entry-1", "3", at=1), _entry(h, "entry-2", "3", at=2)
    h._reconciler.recover_from_existing_positions()
    newer.is_open, newer.is_closed = False, True
    h.ctx.order_tracker.clear_entry_order()
    assert _try_to_enter(h) == []
    assert h.cancelled == [], "it may be another deployment's; it is not withdrawn from here"
    older.is_open, older.is_closed = False, True
    assert len(_try_to_enter(h)) == 1


@pytest.mark.parametrize(
    "order",
    [
        {"side": OrderSide.SELL, "quantity": "1"},
        {"side": OrderSide.BUY, "quantity": "1", "reduce_only": True},
        {"side": OrderSide.BUY, "quantity": "1", "strategy_id": StrategyId("Other-000")},
    ],
    ids=["a plain close", "reduce-only", "another strategy's"],
)
def test_what_is_not_an_entry_of_this_strategy_is_not_taken_for_one(order) -> None:
    h = _started(held="1")
    found = _entry(h, "found", order["quantity"], side=order["side"])
    found.is_reduce_only = order.get("reduce_only", False)
    found.strategy_id = order.get("strategy_id", h.strategy_id)
    h._reconciler.recover_from_existing_positions()
    assert h.ctx.order_tracker.entry_order_id is None
    assert NautilusTradingStrategy.unowned_entry_orders(h) == []


# As the venue hands them back: typed on its site or in its app, sent by another program
# without an id, or an order the engine numbered by the venue's own id.
_BY_HAND = ["web_Zk3aP9", "ios_9fKq2", "6gCrw2kRUAF9CvJDGP16IP", "28141225091"]


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize("found", [_BY_HAND[:1], _BY_HAND], ids=["one", "several"])
def test_an_order_placed_by_hand_is_left_alone(mode, found) -> None:
    h = _started(mode)
    for at, order_id in enumerate(found):
        _entry(h, "", "3", at=at, order_id=order_id)
    h._reconciler.recover_from_existing_positions()
    assert h.ctx.order_tracker.entry_order_id is None
    assert NautilusTradingStrategy.unowned_entry_orders(h) == [] and _errors(h) == []
    said = [call.args[0] for call in h.log.warning.call_args_list]
    assert all(any(order_id in line for line in said) for order_id in found)
    # The entries of this strategy go on beside it, and none of them withdraws it.
    assert len(_try_to_enter(h)) == 1
    h.orders[h.ctx.order_tracker.entry_order_id].is_open = False
    h.orders[h.ctx.order_tracker.entry_order_id].is_closed = True
    assert len(_try_to_enter(h)) == 1
    assert h.cancelled == []


def test_an_order_placed_by_hand_does_not_hide_the_entry_left_resting() -> None:
    h = _started()
    _entry(h, "entry-1", "3", at=1)
    _entry(h, "", "3", at=2, order_id="web_Zk3aP9")
    h._reconciler.recover_from_existing_positions()
    assert h.ctx.order_tracker.entry_order_id == _id("entry-1")
    assert _errors(h) == []


def test_an_order_that_may_be_this_strategys_is_not_followed_and_holds_entries_back() -> None:
    """The bare UUID a toolkit before this one gave its entries says nothing about whose it is,
    and another deployment's says no more."""
    h = _started()
    unmarked = _entry(h, "", "3", order_id="0f8fad5bd9cb469fa16570867728950e")
    h._reconciler.recover_from_existing_positions()
    assert h.ctx.order_tracker.entry_order_id is None
    assert NautilusTradingStrategy.unowned_entry_orders(h) == [unmarked]
    assert _try_to_enter(h) == [] and h.cancelled == []
    (said, _held) = _errors(h)
    assert "0f8fad5bd9cb469fa16570867728950e" in said and "cancel it at the venue" in said
    _fill(h, unmarked, "3", held="3")
    assert _covered(h) == [D("3")]


def test_with_no_readable_account_no_order_is_taken_over() -> None:
    h = _started()
    h.cache.account_for_venue = lambda _venue: None
    _entry(h, "entry-1", "3")
    h._reconciler.recover_from_existing_positions()
    assert h.ctx.order_tracker.entry_order_id is None
    assert len(_errors(h)) == 1
    assert _try_to_enter(h) == []


@pytest.mark.parametrize("mode", _MODES)
def test_a_position_left_without_protection_gets_it_at_the_start(mode) -> None:
    h = _started(mode, held="2")
    h._reconciler.recover_from_existing_positions()
    assert _covered(h) == ([D("2")] if mode is not SLTPMode.TICK else [])
    assert h.ctx.tick_monitor is None or h.ctx.tick_monitor.is_active
    if mode is not SLTPMode.TICK:
        assert any("protection short by 2" in c.args[0] for c in h.log.warning.call_args_list)


def _unfollowed(h: Harness) -> list[str]:
    s = NS(_contexts={"BTC-USDT": h.ctx})
    return [str(order_id) for order_id, _ in NautilusTradingStrategy.take_unfollowed_fills(s)]


@pytest.mark.parametrize("name", ["web_4f2Kd81x", None], ids=["placed by hand", "without a mark"])
@pytest.mark.parametrize("mode", _MODES)
def test_the_fill_of_an_order_not_followed_is_covered_at_once_and_said(mode, name) -> None:
    """The account has one position per instrument: whoever sent it, this strategy holds it."""
    h = _started(mode)
    order = _entry(h, "", "3", order_id=ClientOrderId(name or UUID(int=5, version=4).hex))
    h._reconciler.recover_from_existing_positions()
    _fill(h, order, "3", held="3")
    if mode.uses_tick_monitor and not mode.uses_exchange_sl:
        assert h.ctx.tick_monitor.is_active
    else:
        assert _covered(h) == [D("3")]
    (said,) = [error for error in _errors(h) if "does not follow" in error]
    assert str(order.client_order_id) in said
    assert _unfollowed(h) == [str(order.client_order_id)]
    assert _unfollowed(h) == [], "each is handed over once"


def test_a_sale_by_hand_that_only_takes_from_the_position_is_no_alarm() -> None:
    h = _started(held="3")
    h._reconciler.recover_from_existing_positions()
    h.sent.clear()
    by_hand = _entry(h, "", "1", side=OrderSide.SELL, order_id=ClientOrderId("web_4f2Kd81x"))
    _fill(h, by_hand, "1", held="2")
    assert (_covered(h), _unfollowed(h)) == ([], [])


def test_two_deployments_of_one_strategy_on_one_account_do_not_take_each_others_entry() -> None:
    """Both strategies have the same name. Only the deployment tells their orders apart."""
    h = _started()
    h.order_factory.trader_id = "CUSTOS-another"
    theirs = _entry(h, "entry-1", "3")
    h._reconciler.recover_from_existing_positions()
    assert h.ctx.order_tracker.entry_order_id is None
    assert theirs.client_order_id in h.ctx.unowned_entry_order_ids
    assert _try_to_enter(h) == []
    assert h.cancelled == []
    theirs.is_open, theirs.is_closed = False, True
    assert len(_try_to_enter(h)) == 1


@pytest.mark.parametrize("live", [True, False])
def test_forgetting_the_orders_of_a_position_keeps_an_entry_the_venue_still_has(live) -> None:
    h = _started()
    entry = _entry(h, "entry-1", "3")
    entry.is_open, entry.is_closed = live, not live
    h.ctx.order_tracker.set_sl_order(ClientOrderId("stop-1"), D("1"))
    h.ctx.order_tracker.set_entry_order(entry.client_order_id, 1)
    clear_settled_orders(h, h.ctx)
    assert h.ctx.order_tracker.sl_order_ids == []
    assert h.ctx.order_tracker.entry_order_id == (entry.client_order_id if live else None)
