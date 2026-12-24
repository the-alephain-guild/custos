"""After a start the engine has no position for the coins a cash account holds. The stop that an
earlier run left for them stays as long as they are there."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode
from nautilus_trader.model import OrderSide, OrderType

from tests.toolkit._strategy_harness import Harness
from tests.toolkit.test_spot_release_on_engine import _FLAT, _SPOT, _run, _Spot

D = Decimal
_MODES = ["hybrid", "exchange", "tick"]
_STOP = (D("70000"), D("0.06"))


def _leave(*, earlier: bool, listed: bool = False):
    def then(s, ctx, _bar) -> None:
        price, quantity = _STOP
        stop = s.order_factory.stop_market(
            instrument_id=ctx.instrument_id,
            order_side=OrderSide.SELL,
            quantity=_SPOT.make_qty(quantity),
            trigger_price=_SPOT.make_price(price),
        )
        s.submit_order_list([stop]) if listed else s.submit_order(stop)
        if earlier:  # as a start finds it: this run never sent it
            s._earlier_spot_stops._sent.clear()

    return then


@pytest.mark.parametrize("mode", _MODES)
def test_it_stays_while_the_coins_are_there(tmp_path, mode) -> None:
    ran = _run(tmp_path, mode, {0: _leave(earlier=True)}, kind=_Spot, ohlc=[_FLAT] * 6, coins="0.1")
    assert ran.rested[-1] == [_STOP]
    said = [line for line in ran.strategy.said if "earlier_spot_stop_kept" in line]
    assert len(said) == 1


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize("listed", [False, True])
def test_one_this_run_sent_is_swept(tmp_path, mode, listed) -> None:
    """Whatever else the account holds: the engine has seen what this run bought and sold."""
    ran = _run(
        tmp_path,
        mode,
        {0: _leave(earlier=False, listed=listed)},
        kind=_Spot,
        ohlc=[_FLAT] * 6,
        coins="0.1",
    )
    assert ran.rested[-1] == []


# ---- on the harness --------------------------------------------------------------------


def _left(coins: str | None, account: str = "CASH", **kw) -> tuple[Harness, NS, NS]:
    h = Harness(mode=SLTPMode.EXCHANGE)
    h.positions = []
    held = NS(coins=coins)

    def balance(_currency):
        return None if held.coins is None else NS(as_decimal=lambda: D(held.coins))

    h.cache.account_for_venue = lambda _venue: NS(
        account_type=account, balance_free=lambda _c: None, balance_total=balance
    )
    order = {
        "order_side": OrderSide.SELL,
        "quantity": D("1"),
        "trigger_price": D("95"),
        "reduce_only": account != "CASH",
        **kw,
    }
    stop = h.order(order.pop("kind", OrderType.STOP_MARKET), **order)
    stop.client_order_id = "O-20261224-000000-001-000-1"
    h.orders = {stop.client_order_id: stop}
    return h, stop, held


def _sweep(h: Harness, minutes: int = 3) -> list:
    for _ in range(minutes):
        h.now_ns += 60 * 1_000_000_000
        OrderReconciler(h).sweep_stale_orders_for_pair(h.ctx)
    return h.cancelled


def test_it_goes_once_the_coins_are_gone() -> None:
    h, stop, held = _left("1")
    assert _sweep(h) == []
    held.coins = "0"
    assert stop in _sweep(h) or stop.client_order_id in _sweep(h)


@pytest.mark.parametrize("coins", [None, "0", "0.0000001"])
def test_nothing_left_to_sell(coins) -> None:
    h, _, _ = _left(coins)
    assert _sweep(h)


@pytest.mark.parametrize(("coins", "stays"), [("0.04", False), ("0.06", True)])
def test_too_little_for_any_order_to_sell(coins, stays) -> None:
    """At a price of 100 and a minimum of 5 the venue takes no order for 0.04."""
    h, _, _ = _left(coins)
    usdt = object()
    h.cache.instrument = lambda _id: NS(
        base_currency=object(),
        quote_currency=usdt,
        size_increment=NS(as_decimal=lambda: D("0.001")),
        min_quantity=None,
        min_notional=NS(currency=usdt, as_decimal=lambda: D("5")),
    )
    h.cache.bar = lambda _bar_type: NS(close=D("100"))
    assert bool(_sweep(h)) is not stays


def test_a_margin_account_sweeps_as_before() -> None:
    h, _, _ = _left("1", "MARGIN")
    assert _sweep(h)


@pytest.mark.parametrize("kind", [OrderType.STOP_LIMIT, OrderType.TRAILING_STOP_MARKET])
def test_every_kind_of_stop(kind) -> None:
    h, _, _ = _left("1", kind=kind)
    assert _sweep(h) == []


def test_a_take_profit_is_no_stop() -> None:
    h, _, _ = _left("1", kind=OrderType.LIMIT)
    assert _sweep(h)


def test_only_what_may_still_rest_is_remembered() -> None:
    h, stop, _ = _left("1")
    kept = h._earlier_spot_stops
    h.cache.order = h.orders.get
    kept.sent(stop)
    later = h.order(OrderType.STOP_MARKET, order_side=OrderSide.SELL, quantity=D("1"))
    later.client_order_id = "O-20261224-000000-001-000-2"
    h.orders[later.client_order_id] = later
    kept.sent(later)
    assert kept._sent == {stop.client_order_id, later.client_order_id}
    stop.is_closed = True
    kept.sent(later)
    assert kept._sent == {later.client_order_id}
    kept.sent(h.order(OrderType.STOP_MARKET, order_side=OrderSide.BUY, quantity=D("1")))
    assert kept._sent == {later.client_order_id}
