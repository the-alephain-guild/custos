"""risk.trade.unprotected_close_after: what no stop covers for that long is closed."""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

import pytest

pytest.importorskip("nautilus_trader")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from custos_toolkit.config.loader import load_config  # noqa: E402
from custos_toolkit_nautilus.adapter.config.risk import (  # noqa: E402
    StopLossConfig,
    TradeRiskConfig,
)
from custos_toolkit_nautilus.adapter.orders import _CLOSE_INFLIGHT_TIMEOUT_NS  # noqa: E402
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode  # noqa: E402
from msgspec.structs import force_setattr  # noqa: E402
from nautilus_trader.model import OrderSide, OrderType  # noqa: E402

from tests.toolkit._protective_harness import (  # noqa: E402,F401
    any_venue_measured,
    fill_entry,
    reject,
    stops,
)
from tests.toolkit.test_a_position_without_its_stop import (  # noqa: E402
    _BUSY,
    _NO_ROOM,
    _PLAIN,
    _SEC,
    _accept,
    _follow,
    _held,
    _pass,
    _refuse,
    _report,
    _resting,
    _slots,
)
from tests.toolkit.test_a_stop_the_market_passed import _risk  # noqa: E402
from tests.toolkit.test_entry_in_flight_on_engine import _STOPS  # noqa: E402
from tests.toolkit.test_protective_checkpoint_on_engine import _private  # noqa: E402
from tests.toolkit.test_protective_quarantine_on_engine import (  # noqa: E402
    _ENTER_AND_FAIL,
    _watched,
)
from tests.toolkit.test_reversal_closes_first import (  # noqa: E402
    _HOUR_NS,
    _bars,
    _engine,
    _enter,
    _Gated,
    _in_mode,
)

pytestmark = pytest.mark.usefixtures("any_venue_measured")

D = Decimal
_AFTER = 90


def _limited(mode: SLTPMode = SLTPMode.EXCHANGE, after: int = _AFTER):
    """A long of one whose every stop the venue refuses."""
    h = _held(mode)
    h.config.risk.trade.unprotected_close_after = after
    h._close_position_with_fallback = lambda position: h.closed.append((h.now_ns, position))
    return h


def _run(h, seconds: int, *, stop: str | None = _PLAIN, close: str | None = None) -> None:
    """Let time pass, the venue refusing the stops and closes that go out."""
    for _ in range(seconds):
        sent, closed = len(h.sent), len(h.closed)
        h.advance(1)
        if close is not None:
            for _close in h.closed[closed:]:
                order = h.order(
                    OrderType.MARKET, order_side=OrderSide.SELL, quantity=D("1"), reduce_only=True
                )
                h.ctx.order_tracker.add_close_order(order.client_order_id)
                _refuse(h, order, close)
        if stop is not None:
            for order in h.sent[sent:]:
                if order.order_type is OrderType.STOP_MARKET:
                    _refuse(h, order, stop)


def _said(h, what: str) -> int:
    return sum(what in call.args[0] for call in h.log.error.call_args_list)


@pytest.mark.parametrize("mode", [SLTPMode.EXCHANGE, SLTPMode.HYBRID])
def test_after_that_long_it_is_closed_once(mode) -> None:
    h = _limited(mode)
    start = h.now_ns
    _refuse(h, _resting(h))
    _run(h, _AFTER - 1)
    assert h.closed == [] and len(h.sent) == 3, "every try to place it comes first"
    _run(h, 3)
    ((at, position),) = h.closed
    assert position is h.position and at - start < (_AFTER + 1) * _SEC
    assert not h.ctx.order_tracker.can_submit_close(at + _CLOSE_INFLIGHT_TIMEOUT_NS - 1)
    assert _said(h, "unprotected_too_long (refused_by_venue, close 1 of 5)") == 1
    assert _report(h), "it is told until the position is gone"
    h.positions = []
    h._unprotected.wake(h.ctx)
    assert h.alerts == {} and _report(h) == []


def test_unless_told_so_nothing_is_closed() -> None:
    h = _limited(after=0)
    _refuse(h, _resting(h))
    _run(h, 7_200)
    assert h.closed == [] and h._unprotected.any()


def test_a_stop_that_came_back_in_time_ends_the_count() -> None:
    h = _limited()
    _refuse(h, _resting(h))
    _run(h, 80)
    stop = _resting(h)
    _accept(h, stop)
    _run(h, 60)
    _refuse(h, stop)
    _run(h, _AFTER - 1)
    assert h.closed == []
    _run(h, 2)
    assert len(h.closed) == 1


def test_only_what_no_stop_covers_is_closed() -> None:
    h = _limited()
    stop = _resting(h)
    stop.quantity = stop.leaves_qty = D("0.6")
    h.ctx.order_tracker.remove_order(stop.client_order_id)
    _follow(h, stop)
    h._unprotected.wake(h.ctx)
    _run(h, _AFTER + 2)
    (part,) = (o for o in h.sent if o.order_type is OrderType.MARKET)
    assert (part.side, D(str(part.quantity)), part.is_reduce_only) == (
        OrderSide.SELL,
        D("0.4"),
        True,
    )
    assert h.closed == [] and stop.is_open


def test_an_unanswered_stop_counts_as_none() -> None:
    h = _limited()
    stop = _resting(h)
    stop.is_open, stop.ts_last = False, h.now_ns
    h._unprotected.wake(h.ctx)
    _run(h, _AFTER - 1, stop=None)
    assert h.closed == []
    _run(h, 5, stop=None)
    assert len(h.closed) == 1


def test_the_time_the_order_gate_refused_does_not_count() -> None:
    h = _limited()
    submit = h.submit_order
    h.submit_order = lambda order: h.orders.pop(order.client_order_id) and False
    h._unprotected.wake(h.ctx)
    h.advance(1_000)
    assert h.closed == []
    h.submit_order = submit
    _run(h, 80)
    assert h.closed == [], "it counts from when the gate last refused"
    _run(h, 75)
    assert h.closed


def test_a_refused_close_is_sent_again_five_times_and_then_somebody_has_to_look() -> None:
    h = _limited()
    _refuse(h, _resting(h))
    _run(h, 400, close="code=-2019, msg=Margin is insufficient.")
    assert len(h.closed) == 5
    gaps = [b[0] - a[0] for a, b in zip(h.closed, h.closed[1:], strict=False)]
    assert all(gap >= _CLOSE_INFLIGHT_TIMEOUT_NS for gap in gaps)
    assert _said(h, "unprotected_close_given_up") == 1
    tried = len(h.sent)
    _run(h, 61)
    assert len(h.sent) > tried, "the stop is still tried"
    assert _report(h) and h._unprotected.any()


def test_the_pause_after_an_overloaded_venue_costs_no_try() -> None:
    h = _limited()
    _refuse(h, _resting(h))
    _run(h, _AFTER + 2, close=_BUSY)
    assert len(h.closed) == 1
    h.ctx.order_tracker.set_close_cooldown(h.now_ns, 300 * _SEC)
    _run(h, 295)
    assert len(h.closed) == 1 and h.ctx.unprotected.closes == 1
    _run(h, 10)
    assert len(h.closed) == 2


def test_a_close_that_took_a_part_is_followed_by_as_many_as_it_takes() -> None:
    h = _limited()
    _refuse(h, _resting(h))
    for _ in range(400):
        closed = len(h.closed)
        _run(h, 1)
        if len(h.closed) > closed:
            h.position.quantity -= D("0.1")
    assert len(h.closed) >= 8
    assert not _said(h, "unprotected_close_given_up")


def test_what_is_left_of_the_entry_goes_first() -> None:
    h = _limited()
    entry = h.order(OrderType.LIMIT, order_side=OrderSide.BUY, quantity=D("1"))
    h.ctx.order_tracker.set_entry_order(entry.client_order_id, side=1)
    _refuse(h, _resting(h))
    _run(h, _AFTER - 1)
    assert h.cancelled == []
    _run(h, 2)
    assert h.cancelled == [entry.client_order_id]


def test_refused_for_lack_of_room_the_position_is_closed_in_the_end() -> None:
    """A resting take-profit takes up the room: the refusal has it cancelled."""
    h = _limited()
    target = h.order(OrderType.LIMIT, order_side=OrderSide.SELL, quantity=D("1"), reduce_only=True)
    h.ctx.order_tracker.add_tp_order(target.client_order_id)
    _refuse(h, _resting(h))
    _run(h, _AFTER + 10, close=_NO_ROOM)
    assert target.client_order_id in h.cancelled and len(h.closed) >= 2


def test_a_shutdown_is_the_runners_to_carry_out() -> None:
    h = _limited()
    _refuse(h, _resting(h))
    _run(h, _AFTER - 1)
    h._shutdown_position_policy = "preserve"
    _run(h, 10)
    assert h.closed == []


# ---- a strategy that prices its own stops ----------------------------------------------


def _refuse_all(h, seconds: int) -> list:
    """The closes sent while the venue refuses every order."""
    closes: list = []
    seen = len(h.sent)
    for _ in range(seconds):
        _pass(h, 1)
        for order in h.sent[seen:]:
            if order.order_type is OrderType.MARKET:
                closes.append(order)
            reject(h, order, _PLAIN)
        h._unprotected.wake(h.ctx)
        seen = len(h.sent)
    return closes


def test_its_position_is_closed_as_well_and_a_refusal_told() -> None:
    h = _slots()
    h.config.risk.trade.unprotected_close_after = _AFTER
    fill_entry(h, "1")
    reject(h, stops(h)[-1], _PLAIN)
    h._unprotected.wake(h.ctx)
    assert _refuse_all(h, _AFTER - 1) == []
    closes = _refuse_all(h, 200)
    assert len(closes) == 5
    assert {(o.side, D(str(o.quantity)), o.is_reduce_only) for o in closes} == {
        (OrderSide.SELL, D("1"), True)
    }
    assert _said(h, "unprotected_close_given_up") == 1


def test_a_position_whose_stops_could_not_be_told_apart_is_not_closed() -> None:
    h = _slots()
    h.config.risk.trade.unprotected_close_after = _AFTER
    h._protective_stops.mark_unreclaimed(h.ctx, "two of a kind rest")
    h._unprotected.wake(h.ctx)
    assert _refuse_all(h, 300) == []
    assert _report(h)


# ---- on the simulated exchange ---------------------------------------------------------


def _lose_every_stop(s) -> None:
    """The resting stop goes, and whoever stands between keeps every other."""
    submit = s.submit_order
    s.submit_order = lambda order, *args: (
        True if order.order_type.name in _STOPS else submit(order, *args)
    )
    for order in s.cache.orders_open():
        if order.order_type.name in _STOPS:
            (getattr(s, "_venue_cancel_order", None) or s.cancel_order)(order, None, None)


@pytest.mark.parametrize(
    "mode", ["exchange", "hybrid", "native_trailing", "strategy", "quarantined"]
)
def test_on_the_engine_the_position_is_gone_before_the_next_bar(tmp_path, mode) -> None:
    lost: list[int] = []

    def lose(s) -> None:
        lost.append(s.clock.timestamp_ns())
        _lose_every_stop(s)

    if mode == "quarantined":
        strategy = _watched(
            tmp_path,
            _private(tmp_path.resolve() / "checkpoint"),
            _ENTER_AND_FAIL,
            {2: lambda s, _ctx: lose(s)},
        )
    else:
        script = {0: _enter("600"), 2: lambda s, _ctx, _bar: lose(s)}
        strategy = _in_mode(tmp_path, mode, script, _Gated)
    force_setattr(strategy.config.risk.trade, "unprotected_close_after", _AFTER)
    engine = _engine(strategy, _bars(5))
    try:
        engine.run()
        held = strategy.cache.positions_open()
        exits = [
            (o.is_reduce_only, o.ts_last - lost[0])
            for o in strategy.cache.orders()
            if o.order_type is OrderType.MARKET and o.side is OrderSide.SELL
        ]
    finally:
        engine.dispose()
    ((only_reduces, after),) = exits
    assert held == [] and only_reduces
    assert _AFTER * _SEC <= after < (_AFTER + 10) * _SEC < _HOUR_NS


# ---- the setting -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "method", "after", "fits"),
    [
        ("exchange", "atr", 60, True),
        ("exchange", "fixed", 60, True),
        ("exchange", "none", 60, False),
        ("exchange", "trailing", 60, False),
        ("hybrid", "none", 60, True),
        ("native_trailing", "none", 60, True),
        ("strategy", "none", 60, True),
        ("tick", "atr", 60, False),
        ("tick", "atr", 0, True),
        ("exchange", "atr", 59, False),
        ("exchange", "atr", -1, False),
    ],
)
def test_a_setting_that_could_not_do_what_it_says_is_refused(mode, method, after, fits) -> None:
    def build() -> TradeRiskConfig:
        return TradeRiskConfig(
            sl_tp_mode=mode,
            stop_loss=StopLossConfig(method=method),
            unprotected_close_after=after,
        )

    if fits:
        assert build().unprotected_close_after == after
        return
    with pytest.raises(ValueError, match="unprotected_close_after"):
        build()


def test_the_file_sets_it(tmp_path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("strategy:\n  name: s\n", encoding="utf-8")
    assert _risk(load_config(path)).unprotected_close_after == 0
    path.write_text(
        "strategy:\n  name: s\nrisk:\n  trade:\n    unprotected_close_after:\n      value: 300\n",
        encoding="utf-8",
    )
    assert _risk(load_config(path)).unprotected_close_after == 300
