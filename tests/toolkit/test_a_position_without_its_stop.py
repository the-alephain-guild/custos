"""A stop that is refused, lost or never answered is placed again by a timer, new entries
wait for it, and exits do not."""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest

pytest.importorskip("nautilus_trader")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from custos_toolkit.signals.types import Signal, SignalDirection  # noqa: E402
from custos_toolkit_nautilus.adapter import trading_strategy  # noqa: E402
from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler  # noqa: E402
from custos_toolkit_nautilus.adapter.coordinators.slot_quarantine import (  # noqa: E402
    SlotQuarantine,
)
from custos_toolkit_nautilus.adapter.coordinators.unprotected import (  # noqa: E402
    ANSWER_WAIT_NS,
    timer_name,
)
from custos_toolkit_nautilus.adapter.pair_context import Unprotected  # noqa: E402
from custos_toolkit_nautilus.adapter.protective_replacement import RunDeclaration  # noqa: E402
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode  # noqa: E402
from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy  # noqa: E402
from nautilus_trader.model import OrderSide, OrderType  # noqa: E402

from tests.toolkit._protective_harness import (  # noqa: E402,F401
    accept,
    any_venue_measured,
    cancel_confirmed,
    fill_entry,
    reject,
    slot_harness,
    stops,
)
from tests.toolkit._strategy_harness import Harness  # noqa: E402
from tests.toolkit.test_entry_in_flight_on_engine import _STOPS  # noqa: E402
from tests.toolkit.test_protective_checkpoint_on_engine import _private, _slot_stops  # noqa: E402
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
    _Reversing,
)

pytestmark = pytest.mark.usefixtures("any_venue_measured")

D = Decimal
_SEC = 1_000_000_000
_PLAIN = "code=-1111, msg=Precision is over the maximum."
_NO_ROOM = "code=-2022, msg=ReduceOnly Order is rejected."
_BUSY = "code=-1003, msg=Too many requests."
_MODES = [SLTPMode.EXCHANGE, SLTPMode.HYBRID]


def _held(mode: SLTPMode = SLTPMode.EXCHANGE) -> Harness:
    """A long of one at 100 without a stop. An order sent has no answer yet."""
    h = Harness(mode=mode)
    h.cache.account_for_venue = lambda _venue: NS(account_type="MARGIN")
    h._reconciler = OrderReconciler(h)
    h.sent_ns = []

    def submit(order) -> None:
        order.is_open, order.ts_last = False, h.now_ns
        h.sent.append(order)
        h.sent_ns.append(h.now_ns)

    h.submit_order = submit
    return h


def _follow(h: Harness, order: NS) -> None:
    add = {
        SLTPMode.EXCHANGE: h.ctx.order_tracker.add_sl_order,
        SLTPMode.HYBRID: h.ctx.order_tracker.add_exchange_sl_order,
        SLTPMode.NATIVE_TRAILING: h.ctx.order_tracker.add_exchange_sl_order,
    }[h._mode]
    add(order.client_order_id, D(str(order.quantity)))


def _resting(h: Harness) -> NS:
    stop = h.order(
        OrderType.STOP_MARKET,
        order_side=OrderSide.SELL,
        quantity=D("1"),
        trigger_price=D("95"),
        reduce_only=True,
    )
    _follow(h, stop)
    return stop


def _refuse(h: Harness, order: NS, reason: str = _PLAIN) -> None:
    order.is_open, order.is_closed = False, True
    h._reconciler.handle_order_rejected(
        NS(instrument_id=h.instrument.id, client_order_id=order.client_order_id, reason=reason)
    )
    h._unprotected.wake(h.ctx)


def _end(h: Harness, order: NS) -> None:
    order.is_open, order.is_closed = False, True
    h._unprotected.wake(h.ctx)


def _accept(h: Harness, order: NS) -> None:
    order.is_open = True
    h._unprotected.wake(h.ctx)


def _report(h: Harness) -> list:
    return list(h._unprotected.report())


def _offsets(h: Harness, start_ns: int) -> list[int]:
    return [round((at - start_ns) / _SEC) for at in h.sent_ns]


# ---- placed again ----------------------------------------------------------------------


@pytest.mark.parametrize("mode", _MODES)
def test_a_withdrawn_stop_comes_back_at_once(mode) -> None:
    h = _held(mode)
    _end(h, _resting(h))
    assert h.sent == [], "nothing is sent from within an event"
    h.advance(0.01)
    (stop,) = h.sent
    assert (stop.order_type, stop.side, D(str(stop.quantity)), stop.is_reduce_only) == (
        OrderType.STOP_MARKET,
        OrderSide.SELL,
        D("1"),
        True,
    )
    assert _report(h)[0].reason == "withdrawn"
    _accept(h, stop)
    assert _report(h) == [] and h.ctx.unprotected is None
    assert h.alerts == {}


@pytest.mark.parametrize(
    ("reason", "offsets"),
    [(_PLAIN, [2, 10, 30, 90, 150]), (_BUSY, [10, 30, 90, 150])],
)
def test_a_refused_stop_is_tried_ever_more_slowly(reason, offsets) -> None:
    h = _held()
    start = h.now_ns
    _refuse(h, _resting(h), reason)
    for _ in range(170):
        sent = len(h.sent)
        h.advance(1)
        for order in h.sent[sent:]:
            _refuse(h, order, reason)
    assert _offsets(h, start) == offsets


def test_what_the_order_gate_refuses_is_tried_again_too() -> None:
    h = _held()
    asked = []

    def refuse(order) -> bool:
        h.orders.pop(order.client_order_id)
        asked.append(h.now_ns)
        return False

    let_through, h.submit_order = h.submit_order, refuse
    start = h.now_ns
    h._unprotected.wake(h.ctx)
    h.advance(31)
    assert [round((at - start) / _SEC) for at in asked] == [0, 2, 10, 30]
    (row,) = _report(h)
    assert (row.reason, row.code, row.attempts) == ("refused_by_gate", None, 4)
    h.submit_order = let_through
    h.advance(60)
    assert len(h.sent) == 1


@pytest.mark.parametrize("mode", _MODES)
def test_only_the_missing_part_is_placed(mode) -> None:
    h = _held(mode)
    stop = _resting(h)
    stop.quantity = stop.leaves_qty = D("0.6")
    h.ctx.order_tracker.remove_order(stop.client_order_id)
    _follow(h, stop)
    h._unprotected.wake(h.ctx)
    h.advance(0.01)
    assert [D(str(o.quantity)) for o in h.sent] == [D("0.4")]
    assert _report(h)[0].quantity == D("0.4")


def test_a_stop_being_cancelled_is_no_cover() -> None:
    h = _held()
    _refuse(h, _resting(h))
    _resting(h).is_pending_cancel = True
    h._unprotected.wake(h.ctx)
    assert h._unprotected.any()
    h.advance(3)
    assert h._unprotected.any()


def test_right_after_a_fill_a_lost_stop_comes_back_at_once() -> None:
    h = _held()
    h.position.ts_last = h.now_ns
    _end(h, _resting(h))
    h.advance(0.01)
    assert len(h.sent) == 1


def test_a_trailing_stop_is_placed_again_as_one() -> None:
    h = _held(SLTPMode.NATIVE_TRAILING)
    asked = []
    h._sltp_coordinator.submit_native_trailing = lambda _ctx, _signal, *, quantity: asked.append(
        quantity
    )
    _end(h, _resting(h))
    h.advance(0.01)
    assert asked == [D("1")]


def test_the_bar_leaves_a_trailing_stop_that_is_followed_alone() -> None:
    h = _held(SLTPMode.NATIVE_TRAILING)
    h._reconciler.ensure_native_trailing_exists = placed = MagicMock()
    _refuse(h, _resting(h))
    h._reconciler.ensure_native_trailing_protection(h.ctx)
    placed.assert_not_called()


def test_the_bar_leaves_a_stop_that_is_followed_alone() -> None:
    h = _held()
    _refuse(h, _resting(h))
    h._reconciler.ensure_exchange_sl_protection(h.ctx)
    assert h.sent == []


# ---- an order without an answer --------------------------------------------------------


def test_an_order_on_its_way_is_not_sent_twice_and_not_missing_yet() -> None:
    h = _held()
    stop = _resting(h)
    stop.is_open, stop.ts_last = False, h.now_ns
    h._unprotected.wake(h.ctx)
    h.advance(ANSWER_WAIT_NS / _SEC - 0.1)
    assert h.sent == [] and _report(h) == [] and not h._unprotected.any()
    since = stop.ts_last
    h.advance(1)
    (row,) = _report(h)
    assert (row.reason, row.since_ns, row.attempts) == ("unanswered", since, 0)
    assert h._unprotected.any()
    h.advance(300)
    assert h.sent == [], "it may still arrive: a second would cover twice"
    _accept(h, stop)
    assert _report(h) == []


def test_an_order_the_gate_took_and_keeps_is_unanswered_too() -> None:
    h = _held()
    h.submit_order = lambda order: h.orders.pop(order.client_order_id) and True
    h._unprotected.wake(h.ctx)
    h.advance(4)
    since = h.ctx.stop_sent_ns
    assert _report(h)[0].reason == "withdrawn"
    h.advance(3)
    assert (_report(h)[0].reason, h.ctx.stop_sent_ns) == ("unanswered", since)


# ---- when nothing is placed ------------------------------------------------------------


def test_a_tick_exit_is_given_time_to_close() -> None:
    h = _held(SLTPMode.HYBRID)
    stop = _resting(h)
    h.ctx.exit_expected_until_ns = h.now_ns + 5 * _SEC
    _end(h, stop)
    h.advance(4.9)
    assert h.sent == []
    h.advance(1.2)
    assert len(h.sent) == 1


def test_a_tick_exit_says_so_when_it_takes_the_stops_down() -> None:
    from tests.toolkit._strategy_harness import scaled_monitor

    monitor = scaled_monitor(1, exit_pcts=("1",))
    monitor.init_position(D("100"), True)
    h = Harness(mode=SLTPMode.HYBRID, monitor=monitor)
    h.cache.account_for_venue = lambda _venue: NS(account_type="MARGIN")
    _resting(h)
    from custos_toolkit_nautilus.adapter.coordinators import ExecutionCoordinator

    ExecutionCoordinator(h)._execute_trailing_stop_exit_for_pair(h.ctx, D("103"), "stop")
    assert h.cancelled and h.closed == []
    assert h.ctx.exit_expected_until_ns > h.now_ns


def test_whoever_closes_it_is_given_time_too() -> None:
    h = _held()
    h._unprotected.position_is_being_closed(h.instrument.id)
    _end(h, _resting(h))
    h.advance(4.9)
    assert h.sent == []
    h.advance(1.2)
    assert len(h.sent) == 1


def test_while_a_close_is_on_its_way_no_stop_is_placed() -> None:
    h = _held()
    h.ctx.order_tracker.mark_closing(h.now_ns, 5 * _SEC)
    h._unprotected.wake(h.ctx)
    h.advance(4)
    assert h.sent == []
    h.advance(2)
    assert len(h.sent) == 1


def test_a_pause_between_two_closes_is_not_one_on_its_way() -> None:
    h = _held()
    h.ctx.order_tracker.mark_closing(h.now_ns, 5 * _SEC)
    h.ctx.order_tracker.set_close_cooldown(h.now_ns, 300 * _SEC)
    h._unprotected.wake(h.ctx)
    h.advance(0.01)
    assert len(h.sent) == 1


def test_while_coins_are_being_released_no_stop_is_placed() -> None:
    h = _held()
    h.ctx.spot_release = NS()
    h._unprotected.wake(h.ctx)
    h.advance(3)
    assert h.sent == [] and _report(h) == [], "nothing is missing: it is being sold"
    h.ctx.spot_release = None
    h.advance(1.1)
    assert len(h.sent) == 1


def test_a_shutdown_ends_it() -> None:
    h = _held()
    _refuse(h, _resting(h))
    h._shutdown_position_policy = "preserve"
    assert _report(h) == []
    h.advance(5)
    assert h.sent == [] and h.ctx.unprotected is None and _report(h) == []
    h._unprotected.wake(h.ctx)
    assert h.alerts == {}


def test_a_position_that_is_gone_ends_it() -> None:
    h = _held()
    _refuse(h, _resting(h))
    h.positions = []
    h.advance(5)
    assert h.sent == [] and h.ctx.unprotected is None and h.alerts == {}


@pytest.mark.parametrize("quantity", ["0.0005"])
def test_what_no_order_can_sell_waits_for_no_stop(monkeypatch, quantity) -> None:
    from custos_toolkit_nautilus.adapter.coordinators import unprotected

    monkeypatch.setattr(
        unprotected, "read_dust", lambda _c, _i, held, *_: NS() if held < D("0.001") else None
    )
    h = _held()
    h.position.quantity = D(quantity)
    h._unprotected.wake(h.ctx)
    h.advance(1)
    assert h.sent == [] and not h._unprotected.any() and _report(h) == []


def test_a_failure_in_the_timer_is_said_and_tried_again() -> None:
    h = _held()
    ensure, calls = h._reconciler.ensure_exchange_sl_exists, []

    def fail(*args) -> None:
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("no")
        ensure(*args)

    h._reconciler.ensure_exchange_sl_exists = fail
    h._unprotected.wake(h.ctx)
    h.advance(1)
    assert "unprotected_timer_failed" in h.log.error.call_args.args[0]
    h.advance(60)
    assert len(h.sent) == 1


# ---- what is told ----------------------------------------------------------------------


def test_the_report_names_the_venues_code() -> None:
    h = _held()
    since = h.now_ns
    _refuse(h, _resting(h))
    (row,) = _report(h)
    assert row == (str(h.instrument.id), "long", D("1"), since, 0, "refused_by_venue", "-1111")
    h.advance(3)
    _refuse(h, h.sent[-1], "no reason to read a number from 12345")
    (row,) = _report(h)
    assert (row.attempts, row.since_ns, row.code) == (1, since, None)


def test_without_a_price_there_is_nothing_to_send_and_it_says_so() -> None:
    h = _held()
    h._reconciler.ensure_exchange_sl_exists = lambda *_: None
    h._unprotected.wake(h.ctx)
    h.advance(0.01)
    assert _report(h)[0].reason == "price_unavailable"


@pytest.mark.parametrize(
    ("mode", "method"),
    [(SLTPMode.TICK, "atr"), (SLTPMode.EXCHANGE, "none"), (SLTPMode.EXCHANGE, "trailing")],
)
def test_where_no_stop_was_asked_for_it_says_so_and_holds_nothing(mode, method) -> None:
    h = _held(mode)
    h.config.risk.trade.stop_loss.method = method
    h.position.ts_opened = 7
    h._unprotected.wake(h.ctx)
    h.advance(120)
    (row,) = _report(h)
    assert (row.reason, row.since_ns) == ("not_configured", 7)
    assert h.sent == [] and not h._unprotected.any()


def test_a_question_never_fails() -> None:
    s = NS(_unprotected=NS(report=lambda: 1 / 0), log=Harness().log)
    assert NautilusTradingStrategy.unprotected_positions(s) == ()
    assert s.log.error.called


# ---- a strategy that prices its own stops ----------------------------------------------


def _slots(*, ts_last: int = 0) -> Harness:
    h = slot_harness({"addon": D("95")})
    h._reconciler = OrderReconciler(h)
    h.position.ts_last = ts_last
    return h


def _pass(h: Harness, seconds: int) -> None:
    for _ in range(seconds):
        h.clock.advance(_SEC)


def test_its_refused_stop_is_placed_again_without_waiting_for_a_bar() -> None:
    h = _slots()
    fill_entry(h, "1")
    for tries in range(1, 5):
        reject(h, stops(h)[-1])
        h._unprotected.wake(h.ctx)
        (row,) = _report(h)
        assert (row.reason, row.quantity, row.attempts) == ("refused_by_venue", D("1"), tries - 1)
        assert h._unprotected.any()
        _pass(h, 29)
        assert len(stops(h)) == tries, "not before its own cool-down is over"
        _pass(h, 40)
        assert len(stops(h)) == tries + 1
    h.pause.assert_not_called()
    accept(h, stops(h)[-1])
    h._unprotected.wake(h.ctx)
    assert _report(h) == [] and not h._unprotected.any()


def test_its_withdrawn_stop_is_told_at_once_and_given_time() -> None:
    """Whoever closes a position by hand cancels its stops first."""
    h = _slots()
    fill_entry(h, "1")
    accept(h, stops(h)[-1])
    cancel_confirmed(h, stops(h)[-1])
    h._unprotected.wake(h.ctx)
    _pass(h, 1)
    assert _report(h)[0].reason == "withdrawn"
    _pass(h, 27)
    assert len(stops(h)) == 1
    _pass(h, 4)
    assert len(stops(h)) == 2


def test_what_a_fill_added_is_covered_a_moment_later() -> None:
    h = _slots(ts_last=100 * _SEC)
    h._unprotected.wake(h.ctx)
    _pass(h, 4)
    assert _report(h) == [] and not h._unprotected.any()
    _pass(h, 2)
    assert _report(h)[0].quantity == D("1")


def test_a_part_without_its_stop_is_still_covered() -> None:
    h = _slots()
    fill_entry(h, "1", slot="addon")
    part = [stop for stop in stops(h) if stop.trigger_price == D("95")][-1]
    for stop in stops(h):
        if stop is not part:
            accept(h, stop)
    reject(h, part)
    h._unprotected.wake(h.ctx)
    _pass(h, 6)
    assert _report(h) == [] and not h._unprotected.any()


def test_what_the_order_gate_refuses_of_its_stops_is_told() -> None:
    h = _slots()
    submit = h.submit_order
    h.submit_order = lambda _order: False
    fill_entry(h, "1")
    assert _report(h)[0].reason == "refused_by_gate"
    h.submit_order = submit
    _pass(h, 35)
    assert len(stops(h)) == 1


# ---- entries wait, exits do not --------------------------------------------------------


def _enters(h: Harness) -> bool:
    """Whether an entry that adds to the position reaches the point where it is sized."""
    h._signal_execution_coordinator._has_a_size = has_a_size = MagicMock(return_value=False)
    signal = Signal(direction=SignalDirection.ENTER_LONG, price=D("100"), pair=h.ctx.pair)
    h._signal_execution_coordinator.execute_entry_for_pair(
        h.ctx, signal, D("200"), NS(close=D("100"))
    )
    return has_a_size.called


def test_a_missing_stop_pauses_nothing() -> None:
    h = _held()
    _refuse(h, _resting(h))
    assert not _enters(h)
    h.pause.assert_not_called()
    h.advance(3)
    _accept(h, h.sent[-1])
    assert _enters(h)


def test_another_pairs_missing_stop_holds_this_ones_entry() -> None:
    r = _Reversing()
    other = NS(unprotected=Unprotected(0, "withdrawn"), instrument_id="ETH-USDT.OKX")
    r.h._contexts["other"] = other
    r.h.cache.positions_open = lambda instrument_id=None, **_: [r.h.position]
    r.h.ctx.unprotected = None
    r.c.execute_entry_for_pair(r.h.ctx, r.signal, D("200"), NS(close=D("100")))
    assert r.h.sent == [] and r.h.closed == [], "nor is the open position given up for it"


def test_a_reversal_still_closes_the_position_that_lacks_it() -> None:
    r = _Reversing()
    r.h.ctx.unprotected = Unprotected(0, "withdrawn")
    r.reverse()
    assert r.h.ctx.entry_after_close is not None


# ---- a refused close -------------------------------------------------------------------


def _refused_close(h: Harness, reason: str) -> NS:
    close = h.order(OrderType.MARKET, order_side=OrderSide.SELL, quantity=D("1"), reduce_only=True)
    h.ctx.order_tracker.add_close_order(close.client_order_id)
    _refuse(h, close, reason)
    return close


@pytest.mark.parametrize("mode", _MODES)
def test_a_refused_close_leaves_the_stop_where_it_is(mode) -> None:
    h = _held(mode)
    stop = _resting(h)
    target = h.order(OrderType.LIMIT, order_side=OrderSide.SELL, quantity=D("1"), reduce_only=True)
    h.ctx.order_tracker.add_tp_order(target.client_order_id)
    _refused_close(h, _NO_ROOM)
    assert h.cancelled == [target.client_order_id]
    assert list(h._unprotected._stop_ids(h.ctx)) == [stop.client_order_id]
    assert h.ctx.order_tracker.tp_order_ids == h.ctx.order_tracker.close_order_ids == []
    h.advance(120)
    assert h.sent == [] and _report(h) == []


@pytest.mark.parametrize(("mode", "back_after"), [(SLTPMode.EXCHANGE, 0), (SLTPMode.HYBRID, 7)])
def test_refused_for_lack_of_room_again_everything_goes_and_the_stop_comes_back(
    mode, back_after
) -> None:
    """In hybrid mode the ticks send the close again: it has a moment without the stop."""
    h = _held(mode)
    stop = _resting(h)
    _refused_close(h, _NO_ROOM)
    assert stop.client_order_id not in h.cancelled
    _refused_close(h, _NO_ROOM)
    assert stop.client_order_id in h.cancelled
    assert _report(h)[0].reason == "withdrawn"
    _end(h, stop)
    if back_after:
        h.advance(back_after - 0.1)
        assert h.sent == []
    h.advance(1.2)
    assert [o.order_type for o in h.sent] == [OrderType.STOP_MARKET]


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize("case", ["other_reason", "duplicate", "plain", "late", "reopened"])
def test_two_distinct_reduce_only_closes_of_this_position_must_be_refused(mode, case) -> None:
    h = _held(mode)
    stop = _resting(h)
    tracker = h.ctx.order_tracker
    first = _refused_close(h, _PLAIN if case == "other_reason" else _NO_ROOM)
    if case == "duplicate":
        _refuse(h, first, _NO_ROOM)
    elif case == "plain":
        close = h.order(OrderType.MARKET, order_side=OrderSide.SELL, quantity=D("1"))
        tracker.add_close_order(close.client_order_id)
        _refuse(h, close, _NO_ROOM)
    elif case in ("late", "reopened"):
        h.position.ts_opened = h.now_ns
        tracker.observe_position(h.position.ts_opened, h.now_ns)
        close = h.order(
            OrderType.MARKET, order_side=OrderSide.SELL, quantity=D("1"), reduce_only=True
        )
        tracker.add_close_order(close.client_order_id)
        close.ts_init = h.now_ns + 1
        _refuse(h, close, _NO_ROOM)
        if case == "late":
            _refuse(h, first, _NO_ROOM)
    else:
        _refused_close(h, _NO_ROOM)
    assert stop.client_order_id not in h.cancelled
    assert list(h._unprotected._stop_ids(h.ctx)) == [stop.client_order_id]
    assert _report(h) == []
    assert tracker.close_reject_count == (3 if case == "late" else 2)


@pytest.mark.parametrize("case", ["plain", "wrong_side", "foreign", "stop"])
def test_only_a_reduce_only_close_counts_as_refused(case) -> None:
    h = _held()
    stop = _resting(h)
    close = h.order(
        OrderType.STOP_MARKET if case == "stop" else OrderType.MARKET,
        order_side=OrderSide.BUY if case == "wrong_side" else OrderSide.SELL,
        quantity=D("1"),
        reduce_only=case != "plain",
    )
    if case == "foreign":
        close.strategy_id = "other"
    h.ctx.order_tracker.add_close_order(close.client_order_id)
    _refuse(h, close, _NO_ROOM)
    assert not h.ctx.order_tracker.reduce_only_refused
    _refused_close(h, _NO_ROOM)
    assert stop.client_order_id not in h.cancelled


@pytest.mark.parametrize("mode", [*_MODES, SLTPMode.NATIVE_TRAILING])
@pytest.mark.parametrize("tracked", [True, False])
def test_refused_live_closes_never_withdraw_an_existing_stop(mode, tracked) -> None:
    h = _held(mode)
    h.run_declaration = RunDeclaration.of("live")
    stop = h.order(
        OrderType.TRAILING_STOP_MARKET
        if mode is SLTPMode.NATIVE_TRAILING
        else OrderType.STOP_MARKET,
        order_side=OrderSide.SELL,
        quantity=D("1"),
        trigger_price=D("95"),
        reduce_only=True,
    )
    if tracked:
        _follow(h, stop)
    target = h.order(OrderType.LIMIT, order_side=OrderSide.SELL, quantity=D("1"), reduce_only=True)
    h.ctx.order_tracker.add_tp_order(target.client_order_id)
    for _ in range(5):
        _refused_close(h, _NO_ROOM)
        assert stop.client_order_id not in h.cancelled
    assert target.client_order_id in h.cancelled
    h.pause.assert_called_once()
    assert h.ctx.order_tracker.close_reject_count == 5
    if tracked:
        assert list(h._unprotected._stop_ids(h.ctx)) == [stop.client_order_id]
        assert _report(h) == []


def test_refused_again_for_another_reason_the_stop_stays() -> None:
    h = _held()
    stop = _resting(h)
    for _ in range(4):
        _refused_close(h, "code=-2019, msg=Margin is insufficient.")
    assert stop.client_order_id not in h.cancelled
    h.pause.assert_not_called()
    _refused_close(h, "code=-2019, msg=Margin is insufficient.")
    h.pause.assert_called_once()


# ---- on the simulated exchange ---------------------------------------------------------


@pytest.mark.parametrize("mode", ["exchange", "hybrid", "native_trailing"])
def test_on_the_engine_the_stop_is_back_long_before_the_next_bar(tmp_path, mode) -> None:
    class _NoStops(_Gated):
        """The order gate refuses the first three stops. A signal to add comes every bar."""

        tries: list[int] = []

        def submit_order(self, order, *args, **kwargs):
            if order.order_type.name in _STOPS:
                self.tries.append(self.clock.timestamp_ns())
                if len(self.tries) <= 3:
                    held = self.unprotected_positions()
                    self.told = held or getattr(self, "told", ())
                    return False
            return super().submit_order(order, *args, **kwargs)

    _NoStops.tries = []
    seen = []
    script = {0: _enter("600"), 2: lambda s, _ctx, _bar: seen.append(s.covered())}
    strategy = _in_mode(tmp_path, mode, script, _NoStops)
    engine = _engine(strategy, _bars(4))
    try:
        engine.run()
        timers = [n for n in strategy.clock.timer_names() if n.startswith("unprotected-")]
    finally:
        engine.dispose()
    tries = strategy.tries
    assert len(tries) == 4 and tries[-1] - tries[0] < 0.01 * _HOUR_NS
    assert seen == [(D("6"), D("6"))]
    assert strategy.told[0].reason == "refused_by_gate"
    assert timers == []


@pytest.mark.parametrize("mode", ["exchange", "hybrid", "native_trailing"])
def test_on_the_engine_a_stop_somebody_cancelled_comes_back(tmp_path, mode) -> None:
    class _Told(_Gated):
        at: list[tuple[int, str, bool]] = []

        def _tell(self, what: str) -> None:
            self.at.append((self.clock.timestamp_ns(), what, self._unprotected.any()))

        def on_order_canceled(self, event) -> None:
            super().on_order_canceled(event)
            self._tell("cancelled")

        def on_order_accepted(self, event) -> None:
            super().on_order_accepted(event)
            if self.cache.order(event.client_order_id).order_type.name in _STOPS:
                self._tell("accepted")

    def cancel(s, _ctx, _bar) -> None:
        (stop,) = (o for o in s.cache.orders_open() if o.order_type.name in _STOPS)
        s.cancel_order(stop)

    _Told.at = []
    strategy = _in_mode(tmp_path, mode, {0: _enter("600"), 2: cancel}, _Told)
    engine = _engine(strategy, _bars(5))
    try:
        engine.run()
    finally:
        engine.dispose()
    told = strategy.at
    what = [each[1] for each in told]
    lost = what.index("cancelled")
    assert what[lost + 1] == "accepted"
    assert told[lost + 1][0] - told[lost][0] <= _SEC
    assert told[lost + 1][2] is False, "and entries are free again with it"


def _look_after(s, seconds: int, look) -> None:
    s.clock.set_time_alert_ns(
        f"look-{seconds}", s.clock.timestamp_ns() + seconds * _SEC, callback=lambda _event: look()
    )


@pytest.mark.parametrize("mode", ["exchange", "hybrid", "native_trailing"])
def test_on_the_engine_an_emergency_close_has_its_time(tmp_path, mode) -> None:
    """It takes the stops down first. Here its close comes to nothing."""
    seen: dict = {}

    def close_in_vain(s, _ctx, _bar) -> None:
        s.close_position = lambda *_args, **_kwargs: None
        s.emergency_close()
        _look_after(s, 4, lambda: seen.update(then=s.covered()))
        _look_after(s, 10, lambda: seen.update(later=s.covered()))

    strategy = _in_mode(tmp_path, mode, {0: _enter("600"), 2: close_in_vain})
    engine = _engine(strategy, _bars(5))
    try:
        engine.run()
    finally:
        engine.dispose()
    assert seen == {"then": (D("6"), D("0")), "later": (D("6"), D("6"))}


def test_on_the_engine_a_quarantined_position_is_told_and_guarded_between_bars(tmp_path) -> None:
    seen: dict = {}

    def cancelled_by_hand(s, ctx) -> None:
        (stop,) = _slot_stops(s, ctx)
        s._venue_cancel_order(stop, None, None)
        _look_after(s, 3, lambda: seen.update(then=s.unprotected_positions()))
        _look_after(s, 40, lambda: seen.update(later=s.unprotected_positions()))

    strategy = _watched(
        tmp_path,
        _private(tmp_path.resolve() / "checkpoint"),
        _ENTER_AND_FAIL,
        {2: cancelled_by_hand},
    )
    engine = _engine(strategy, _bars(5))
    try:
        engine.run()
    finally:
        engine.dispose()
    assert [(row.reason, row.quantity) for row in seen["then"]] == [("withdrawn", D("6"))]
    assert seen["later"] == ()


def test_a_refused_guard_is_told() -> None:
    s, ctx = MagicMock(), MagicMock()
    ctx.protective_slots.is_done.return_value = False
    ctx.protective_slots.tracked_order_ids.return_value = ["guard"]
    SlotQuarantine(s, MagicMock()).on_refused(ctx, "guard", reason=_PLAIN, at_once=False)
    s._unprotected.refused.assert_called_once_with(ctx, _PLAIN)


def test_a_fill_and_a_bar_have_it_looked_at() -> None:
    s = MagicMock()
    s._mode = SLTPMode.HYBRID
    trading_strategy._after_fill(s, "BTC-USDT.OKX")
    s._unprotected.wake.assert_called_once_with(s._get_context_from_instrument.return_value)
    NautilusTradingStrategy._on_bar_risk_hygiene(s, MagicMock())
    assert s._unprotected.wake.call_count == 2


def test_a_stop_ends_the_timer() -> None:
    h = _held()
    _refuse(h, _resting(h))
    assert timer_name(h.ctx) in h.alerts
    h._unprotected.clear(h.ctx)
    assert h.alerts == {}
