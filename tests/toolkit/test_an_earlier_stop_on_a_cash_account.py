"""After a start the engine has no position for the coins a cash account holds. The stop that an
earlier run left for them stays as long as they are there."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode
from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy
from nautilus_trader.model import OrderSide, OrderType

from tests.toolkit._strategy_harness import Harness
from tests.toolkit.test_protective_slots_on_engine import _enter, _exit
from tests.toolkit.test_spot_release_on_engine import _FLAT, _SPOT, _enter_short, _run, _Spot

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
            s._earlier_spot_stops._sent.discard(stop.client_order_id)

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


def _emergency(s, _ctx, _bar) -> None:
    s.emergency_close()


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize(
    "way", [_emergency, _exit(), _enter_short], ids=["emergency", "exit", "reversal"]
)
def test_no_way_out_of_a_new_position_takes_it_down(tmp_path, mode, way) -> None:
    """The run bought 0.1 beside the coins it found. All of that is sold, and no more."""
    ran = _run(
        tmp_path,
        mode,
        {0: _enter("8000"), 1: _leave(earlier=True), 3: way},
        kind=_Spot,
        ohlc=[_FLAT] * 6,
        coins="0.06",
    )
    assert (ran.sold, ran.held) == ([D("0.1")], 0)
    assert ran.rested[-1] == [_STOP]
    said = [line for line in ran.strategy.said if "emergency_close_leaves_coins" in line]
    if way is _emergency:
        (line,) = said
        assert "quantity=0.060000:" in line and "1 stop(s)" in line
    else:
        assert said == []


@pytest.mark.parametrize(("coins", "said"), [("0.06", True), ("0", False)])
def test_an_emergency_close_with_no_position_says_what_it_leaves(tmp_path, coins, said) -> None:
    script = {2: _emergency}
    if said:
        script[0] = _leave(earlier=True)
    ran = _run(tmp_path, "hybrid", script, kind=_Spot, ohlc=[_FLAT] * 5, coins=coins)
    assert ran.sold == []
    assert ran.rested[-1] == ([_STOP] if said else [])
    lines = [line for line in ran.strategy.said if "emergency_close_leaves_coins" in line]
    assert len(lines) == said


@pytest.mark.parametrize("policy", [None, "flatten", "preserve"])
def test_the_end_of_a_run_leaves_it(tmp_path, policy) -> None:
    """It cancels its own orders and not that one, which the runner is told of."""
    told: list = []
    last: dict = {}

    def end(s, ctx, _bar) -> None:
        told.extend(s.earlier_spot_stops())
        s._shutdown_position_policy = policy
        s.cancel_order = lambda order, *_args, **_kw: last.setdefault("one", []).append(order)
        s.cancel_all_orders = lambda *_args, **_kw: last.setdefault("all", []).append(True)
        s.on_stop()
        last["resting"] = [o.client_order_id for o in s.cache.orders_open()]
        del s.cancel_order, s.cancel_all_orders

    script = {0: _enter("8000"), 1: _leave(earlier=True), 3: end}
    _run(tmp_path, "exchange", script, kind=_Spot, ohlc=[_FLAT] * 5, coins="0.06")
    (left,) = told
    assert "all" not in last and left in last["resting"] and len(last["resting"]) == 2
    cancelled = [order.client_order_id for order in last.get("one", [])]
    assert left not in cancelled and len(cancelled) == (0 if policy == "preserve" else 1)


# ---- what it keeps the strategy from ---------------------------------------------------


def _held_back(ran) -> list[str]:
    return [line for line in ran.strategy.said if "earlier_spot_stop_holds_entry" in line]


def _cancel_stops(s, _ctx, _bar) -> None:
    for order in s.cache.orders_open():
        s.cancel_order(order)


@pytest.mark.parametrize("mode", _MODES)
def test_nothing_is_bought_beside_it(tmp_path, mode) -> None:
    """Were 0.1 bought, the sale of the 0.06 would leave the engine with 0.04, and a sale of
    as much as was bought with nothing: coins without a stop."""
    script = {0: _leave(earlier=True), 1: _enter("8000"), 2: _enter("8000")}
    ran = _run(tmp_path, mode, script, kind=_Spot, ohlc=[_FLAT] * 5, coins="0.06")
    assert ran.bought == [] and ran.rested[-1] == [_STOP]
    first, _second = _held_back(ran)
    assert "cancel the stop at the exchange" in first


def test_once_it_is_cancelled_the_strategy_enters_without_a_restart(tmp_path) -> None:
    script = {
        0: _leave(earlier=True),
        1: _enter("8000"),
        2: _cancel_stops,
        3: _enter("8000"),
    }
    ran = _run(tmp_path, "exchange", script, kind=_Spot, ohlc=[_FLAT] * 6, coins="0.06")
    assert len(ran.bought) == 1 and ran.held == D("0.1")
    assert len(_held_back(ran)) == 1
    assert [quantity for _, quantity in ran.rested[-1]] == [D("0.1")]


@pytest.mark.parametrize("earlier", [True, False])
def test_an_entry_order_that_rests_beside_it_is_cancelled(tmp_path, earlier) -> None:
    """As a start finds both: the one could fill while the other rests."""
    resting: list[list] = []

    def rest(s, ctx, _bar) -> None:
        buy = s.order_factory.limit(
            instrument_id=ctx.instrument_id,
            order_side=OrderSide.BUY,
            quantity=_SPOT.make_qty(D("0.1")),
            price=_SPOT.make_price(D("50000")),
        )
        s.submit_order(buy)
        ctx.order_tracker.set_entry_order(buy.client_order_id, 1)
        if earlier:
            _leave(earlier=True)(s, ctx, _bar)

    def look(s, _ctx, _bar) -> None:
        resting.append([o.side for o in s.cache.orders_open()])

    _run(tmp_path, "exchange", {0: rest, 2: look}, kind=_Spot, ohlc=[_FLAT] * 5, coins="0.06")
    assert resting == [[OrderSide.SELL] if earlier else [OrderSide.BUY]]


# ---- on the harness --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("coins", "account", "held"),
    [("1", "CASH", True), ("0", "CASH", False), (None, "CASH", False), ("1", "MARGIN", False)],
)
def test_what_holds_an_entry(coins, account, held) -> None:
    h, _, _ = _left(coins, account)
    assert h._earlier_spot_stops.holds_entry(h.ctx) is held


def test_a_stop_of_another_instrument_holds_nothing_here() -> None:
    h, stop, _ = _left("1")
    stop.instrument_id = "ETHUSDT.BINANCE"
    h.cache.orders_open = lambda *, instrument_id: [
        order for order in h.orders.values() if order.instrument_id == instrument_id
    ]
    assert h._earlier_spot_stops.holds_entry(h.ctx) is False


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


def test_one_this_run_follows_belongs_to_its_position() -> None:
    """As after a start where the engine does know the position."""
    h, stop, _ = _left("1")
    kept = h._earlier_spot_stops
    assert kept.resting(h.ctx) == [stop]
    h.ctx.order_tracker.add_exchange_sl_order(stop.client_order_id, D("1"))
    assert kept.resting(h.ctx) == []
    h.ctx.order_tracker.clear()
    h.ctx.order_tracker.add_sl_order(stop.client_order_id, D("1"))
    assert kept.resting(h.ctx) == []
    h.ctx.order_tracker.clear()
    stop.strategy_id = "Another-000"
    assert kept.resting(h.ctx) == []


@pytest.mark.parametrize("held", [D("0.4"), D("1")])
def test_what_is_left_is_beside_the_position(held) -> None:
    h, _, _ = _left("1")
    h._contexts = {h.instrument.id: h.ctx}
    h.positions = [h.position]
    h.position.quantity = held
    said = h._earlier_spot_stops.unsold()
    assert len(said) == (held < 1)


def test_an_account_that_cannot_be_read_stops_no_close() -> None:
    def fails(*_args):
        raise RuntimeError("no")

    s = MagicMock(spec=NautilusTradingStrategy)
    s._contexts = {"X": object()}
    s._earlier_spot_stops = NS(unsold=fails, resting=fails)
    s.cache.positions_open.return_value = []
    s._kept_of = lambda instrument_id: NautilusTradingStrategy._kept_of(s, instrument_id)
    assert NautilusTradingStrategy.earlier_spot_stops(s) == ()
    NautilusTradingStrategy._cancel_all_but_kept(s, "X")
    s.cancel_all_orders.assert_called_once_with("X")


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


@pytest.mark.parametrize("fails", [None, "cancel", "close"])
def test_an_emergency_close_beside_it_never_raises(fails) -> None:
    """What else rests is cancelled first, and the close goes out whatever became of that."""
    done: list[str] = []

    def step(name: str):
        def take(_what) -> None:
            done.append(name)
            if name == fails:
                raise RuntimeError("no")

        return take

    s = MagicMock(spec=NautilusTradingStrategy)
    s.log = MagicMock()
    s._checkpoint = MagicMock()
    s._kept_of = lambda _instrument_id: [object()]
    s._cancel_all_but_kept = step("cancel")
    s._close_position_with_fallback = step("close")
    NautilusTradingStrategy._emergency_close_position(s, NS(instrument_id="X"))
    assert done == ["cancel", "close"]
    assert s.log.error.called is (fails is not None)
