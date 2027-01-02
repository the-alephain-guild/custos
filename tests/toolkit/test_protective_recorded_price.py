"""A quarantined position whose stops are gone gets its price back from the checkpoint.

With no position-wide stop at the venue to take the price from, the guard is placed at the
stop price the checkpoint has for the position, unless the price from the position's
average is tighter. What is recorded is about one position: once the venue closed it, a
position on the same side opened afterwards is another one, in the same run and after any
number of restarts.

The first half runs on the in-memory strategy, the second on a real BacktestEngine.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from custos_toolkit_nautilus.adapter.protective_checkpoint import PositionRecord, SectionRecord
from custos_toolkit_nautilus.adapter.strategy_core import BlockReasons, NautilusStrategyCore
from nautilus_trader.model import OrderSide, OrderType, Price, QuoteTick

from tests.toolkit._protective_harness import accept, cancel_confirmed, close, fill
from tests.toolkit._strategy_harness import Harness
from tests.toolkit.test_protective_checkpoint_keeper import (
    _enter,
    _failing_writes,
    _section,
    _working_writes,
    _writes_in_turn,
)
from tests.toolkit.test_protective_checkpoint_on_engine import _engine, _private, _slot_stops
from tests.toolkit.test_protective_closes_on_engine import _held, _market, _resting
from tests.toolkit.test_protective_quarantine_on_engine import (
    _ENTER_AND_FAIL,
    _bars,
    _later,
    _quarantine_now,
    _Watched,
    _watched,
)
from tests.toolkit.test_protective_restart import (
    _EMERGENCY,
    _QUARANTINED,
    _RECORDED,
    _bar,
    _edit,
    _gone,
    _long_of_two,
    _placed,
    _quarantined,
    _record,
    _restart,
    _unexplained,
    _venue_order,
)
from tests.toolkit.test_protective_slots_on_engine import (
    _INSTRUMENT,
    _PRICES,
    _config,
)
from tests.toolkit.test_protective_slots_on_engine import (
    _enter as _enters,
)
from tests.toolkit.test_protective_start_gate_on_engine import _Logged

D = Decimal
_SECOND = 1_000_000_000
# The same from above, for a short whose average is 100 too.
_EMERGENCY_SHORT = D("119.99")


def _said(h: Harness, what: str) -> bool:
    return any(what in call.args[0] for call in h.log.error.call_args_list)


def _stop_price(price: str | None) -> Callable[[SectionRecord], SectionRecord]:
    def change(section: SectionRecord) -> SectionRecord:
        (slot,) = section.slots
        return replace(
            section, slots=(replace(slot, stop_price=None if price is None else D(price)),)
        )

    return change


# ---- which price ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("recorded", "placed", "said"),
    [
        ("90.00", D("90.00"), "the stop price recorded for it"),
        ("80.02", D("80.02"), "the stop price recorded for it"),
        ("80.00", _EMERGENCY, "an emergency price from the position's average"),
        ("70.00", _EMERGENCY, "an emergency price from the position's average"),
        (None, _EMERGENCY, "an emergency price from the position's average"),
    ],
)
def test_a_long_gets_the_tighter_of_the_recorded_and_the_emergency_price(
    tmp_path, recorded, placed, said
) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    _edit(directory, _stop_price(recorded))
    close(stop)
    _restart(h, directory)
    assert _placed(h) == [(D("2"), placed)] and _said(h, said)


def _as_a_short(h: Harness, directory: Path, stop: NS, recorded: str) -> None:
    """The same position the other way round, at the venue and in the file."""
    h.position.is_long, h.position.is_short = False, True
    stop.side, stop.trigger_price = OrderSide.BUY, Price.from_str(recorded)
    h.bars = [NS(close=D("95"), ts_event=0)]

    def change(section: SectionRecord) -> SectionRecord:
        assert section.position is not None
        order = _record(stop, side="BUY", trigger_price=D(recorded))
        return replace(
            _stop_price(recorded)(section),
            position=replace(section.position, side="SHORT"),
            orders=(order,),
        )

    _edit(directory, change)


@pytest.mark.parametrize(
    ("recorded", "placed"),
    [("110.00", D("110.00")), ("119.98", D("119.98")), ("120.00", _EMERGENCY_SHORT)],
)
def test_a_short_gets_the_tighter_of_the_two_as_well(tmp_path, recorded, placed) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    _as_a_short(h, directory, stop, recorded)
    close(stop)
    _restart(h, directory)
    assert _placed(h) == [(D("2"), placed)] and h.sent[0].side is OrderSide.BUY


def test_a_stop_still_at_the_venue_gives_the_price_whatever_is_recorded(tmp_path) -> None:
    h, directory, _stop = _long_of_two(tmp_path)
    _edit(directory, _stop_price("95.00"))
    h.position.quantity = D("3")
    _restart(h, directory)
    assert _placed(h) == [(D("1"), D("90.00"))]
    assert _said(h, "its tightest position-wide stop's price")


@pytest.mark.parametrize("to", ["long", "short"])
def test_a_record_of_the_other_side_says_nothing(tmp_path, to) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    if to == "long":
        _as_a_short(h, directory, stop, "110.00")
    # A short with a stop at 90 would be taken at the market at once, a long at 110 too.
    h.position.is_long, h.position.is_short = to == "long", to == "short"
    h.bars = [NS(close=D("100"), ts_event=0)]
    close(stop)
    _restart(h, directory)
    assert _placed(h) == [(D("2"), _EMERGENCY if to == "long" else _EMERGENCY_SHORT)]


def test_a_price_gone_through_by_now_leaves_at_the_market(tmp_path) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    close(stop)
    h.bars = [NS(close=D("89"), ts_event=0)]
    _restart(h, directory)
    assert _placed(h) == [(D("2"), None)] and h.sent[0].order_type is OrderType.MARKET


def test_a_stop_lost_during_the_run_is_put_back_where_it_was(tmp_path) -> None:
    h, _directory, stop, _ = _quarantined(tmp_path)
    cancel_confirmed(h, stop)
    _bar(h)
    assert _placed(h)[1:] == [(D("2"), _RECORDED)]


# ---- and for which position ----------------------------------------------------------------------


def _lose_everything(h: Harness) -> None:
    for order in list(h.orders.values()):
        if not order.is_closed:
            cancel_confirmed(h, order)


def _next_guard(h: Harness) -> Decimal | None:
    """The price the position is guarded at once nothing of it rests."""
    _lose_everything(h)
    h.now_ns += 31 * _SECOND
    sent = len(h.sent)
    _bar(h)
    (placed,) = _placed(h)[sent:]
    return placed[1]


def _closed_by_the_venue(h: Harness, _directory: Path) -> None:
    """A fill took it to nothing, and the venue reported it closed."""
    _unexplained(h, str(h.position.quantity), OrderSide.SELL, held="0")
    h.position.is_long = True  # of the next one
    h._protective_stops.on_position_closed(h.ctx)


def _only_the_fill_said_so(h: Harness, _directory: Path) -> None:
    _unexplained(h, "3", OrderSide.SELL, held="0")


def _only_the_report_said_so(h: Harness, _directory: Path) -> None:
    _gone(h)
    h._protective_stops.on_position_closed(h.ctx)


def _turned_over_and_back(h: Harness, _directory: Path) -> None:
    _unexplained(h, "4", OrderSide.SELL, held="-1")
    _unexplained(h, "2", OrderSide.BUY, held="1")
    h.position.quantity = D("0")


def _found_gone_at_a_start(h: Harness, directory: Path) -> None:
    _gone(h)
    _restart(h, directory, confirmed=True)


def _found_turned_at_a_start(h: Harness, directory: Path) -> None:
    h.position.quantity, h.position.is_long = D("1"), False
    _restart(h, directory)
    _unexplained(h, "1", OrderSide.BUY, held="0")


def _turned_at_one_start_and_back_at_the_next(h: Harness, directory: Path) -> None:
    for is_long in (False, True):
        h.position.quantity, h.position.is_long = D("1"), is_long
        _restart(h, directory)


_ENDS = {
    "the venue closed it": _closed_by_the_venue,
    "a fill took it to nothing": _only_the_fill_said_so,
    "the venue's report alone": _only_the_report_said_so,
    "through zero and back": _turned_over_and_back,
    "a start confirmed it gone": _found_gone_at_a_start,
    "a start found the other side": _found_turned_at_a_start,
    "one start did, the next did not": _turned_at_one_start_and_back_at_the_next,
}


def _quarantine_that_stays(tmp_path: Path) -> tuple[Harness, Path, BlockReasons]:
    """A stop placed by hand keeps the quarantine up whatever becomes of the position."""
    h, directory, _stop, reasons = _quarantined(tmp_path)
    _venue_order(h, "manual-1", "1", price="50.00")
    return h, directory, reasons


@pytest.mark.parametrize("again", [False, True], ids=["in the run", "after a restart"])
@pytest.mark.parametrize("ends", _ENDS.values(), ids=_ENDS)
def test_a_position_opened_after_the_recorded_one_closed_gets_nothing_from_it(
    tmp_path, ends, again
) -> None:
    h, directory, _ = _quarantine_that_stays(tmp_path)
    ends(h, directory)
    held = D("0") if not h.positions else h.position.quantity
    _unexplained(h, "2", OrderSide.BUY, held=str(held + 2))
    assert h._checkpoint.is_quarantined(h.ctx)
    if again:
        for _ in range(2):
            _restart(h, directory)
        assert h._checkpoint.is_quarantined(h.ctx)
    manual = next(o for key, o in h.orders.items() if str(key) == "manual-1")
    assert manual.is_open
    assert _next_guard(h) == _EMERGENCY


@pytest.mark.parametrize("again", [False, True], ids=["in the run", "after a restart"])
def test_a_position_only_made_smaller_or_larger_is_still_the_recorded_one(tmp_path, again) -> None:
    h, directory, _ = _quarantine_that_stays(tmp_path)
    _unexplained(h, "2", OrderSide.SELL, held="1")
    _unexplained(h, "3", OrderSide.BUY, held="4")
    if again:
        _restart(h, directory)
    assert _next_guard(h) == _RECORDED


def test_a_report_of_no_position_that_nothing_confirms_is_no_word_that_it_closed(tmp_path) -> None:
    """The venue may have answered with nothing. The price is the tighter one either way."""
    h, directory, _ = _quarantine_that_stays(tmp_path)
    quantity = h.position.quantity
    _gone(h)
    _restart(h, directory, confirmed=False)
    h.positions, h.position.quantity = [h.position], quantity
    _restart(h, directory, confirmed=False)
    assert _next_guard(h) == _RECORDED


def test_an_entry_filled_after_such_a_report_is_guarded_at_the_tighter_price_too(tmp_path) -> None:
    h, directory, _ = _quarantine_that_stays(tmp_path)
    _gone(h)
    _restart(h, directory, confirmed=False)
    _unexplained(h, "2", OrderSide.BUY, held="2")
    assert _next_guard(h) == _RECORDED


def test_closed_while_nothing_could_be_written_it_is_over_all_the_same(tmp_path) -> None:
    """The file still speaks of the position that is gone when the next one is quarantined."""
    h, directory, _stop = _long_of_two(tmp_path)
    _failing_writes(h)
    _closed_by_the_venue(h, directory)
    _lose_everything(h)
    _enter(h, "1", held="1")
    recorded = _section(directory).position
    assert recorded is not None and recorded.side == "LONG"
    with h._checkpoint.event():
        h._checkpoint.quarantine(h.ctx, "a test")
    assert _next_guard(h) == _EMERGENCY
    _working_writes(h)
    _bar(h)
    _restart(h, directory)
    assert _next_guard(h) == _EMERGENCY


def test_what_is_written_ahead_for_the_next_position_does_not_bring_the_last_one_back(
    tmp_path,
) -> None:
    """The process ends right after the next position's first stop was written ahead, the
    first write to succeed since the last position closed."""
    h, directory, _stop = _long_of_two(tmp_path)
    _failing_writes(h)
    _closed_by_the_venue(h, directory)
    _lose_everything(h)
    # The entry's own event writes ahead, and its commit fails again.
    _writes_in_turn(h, True, *[False] * 20)
    _enter(h, "1", held="1")
    assert _section(directory).intents != ()
    _restart(h, directory)
    assert h._checkpoint.is_quarantined(h.ctx)
    assert _next_guard(h) == _EMERGENCY


def test_a_quarantine_that_ended_leaves_no_price_for_the_next(tmp_path) -> None:
    """Both within one stretch of failing writes: the file has the first one still."""
    h, directory, stop, reasons = _quarantined(tmp_path)
    _failing_writes(h)
    (guard,) = h.sent
    _closed_by_the_venue(h, directory)
    cancel_confirmed(h, stop)
    cancel_confirmed(h, guard)
    assert _QUARANTINED not in reasons.active()
    _enter(h, "1", held="1")
    with h._checkpoint.event():
        h._checkpoint.quarantine(h.ctx, "another one")
    assert _next_guard(h) == _EMERGENCY


def test_what_is_over_is_forgotten_once_the_next_position_is_written(tmp_path) -> None:
    """Quarantined in the very next event after that."""
    h, _directory, stop = _long_of_two(tmp_path)
    fill(h, stop, "2", position_left="0")
    h._protective_stops.on_position_closed(h.ctx)
    h.protective_stop_price = lambda *_args: D("93")
    _enter(h, "1", held="1")
    with h._checkpoint.event():
        h._checkpoint.quarantine(h.ctx, "a test")
    assert _next_guard(h) == D("93.00")


def test_the_next_position_has_its_own_price_recorded(tmp_path) -> None:
    """Written and quarantined later, it is guarded where its own stop was."""
    h, directory, _stop = _long_of_two(tmp_path)
    _closed_by_the_venue(h, directory)
    _lose_everything(h)
    h.protective_stop_price = lambda *_args: D("93")
    _enter(h, "1", held="1")
    accept(h, h.sent[-1])
    with h._checkpoint.event():
        h._checkpoint.quarantine(h.ctx, "a test")
    assert _next_guard(h) == D("93.00")
    assert _section(directory).position == PositionRecord(
        side="LONG", quantity=D("1"), average=D("100"), tick=D("0.01")
    )


# ---- on a real engine ------------------------------------------------------------------------------


def _emergency_that_closes_nothing(s: _Watched) -> None:
    """Its cancels reach the venue and its close comes to nothing."""
    s._close_position_with_fallback = lambda _position: None
    try:
        s.emergency_close()
    finally:
        del s._close_position_with_fallback


@pytest.mark.parametrize(
    "script", [_ENTER_AND_FAIL, {0: _enters("600")}], ids=["quarantined", "not"]
)
def test_an_emergency_close_that_did_not_close_does_not_loosen_the_stop(tmp_path, script) -> None:
    """On the next bar the stop is back at 90, for a quarantined position as for any other,
    and not at the 80.1 that its average alone would give."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def close_in_vain(s: _Watched, ctx) -> None:
        _emergency_that_closes_nothing(s)
        _later(s, 1000, "cancelled", lambda: seen.update(then=_resting(s, ctx)))
        _later(s, 3_601_000, "a-bar-later", lambda: seen.update(rests=_resting(s, ctx)))

    strategy = _watched(tmp_path, directory, script, {2: close_in_vain})
    engine = _engine(strategy, _bars(6))
    try:
        engine.run()
        held = _held(strategy)
    finally:
        engine.dispose()
    assert (seen["then"], seen["rests"], held) == ([], [(D("6"), D("90.0"))], [D("6")])


def test_with_the_price_below_the_recorded_stop_the_position_leaves(tmp_path) -> None:
    """At the market and at once: the price is recorded at 90 and trades at 88 by then."""
    directory = _private(tmp_path.resolve() / "checkpoint")

    strategy = _watched(
        tmp_path, directory, _ENTER_AND_FAIL, {2: lambda s, _ctx: _emergency_that_closes_nothing(s)}
    )
    engine = _engine(strategy, [*_bars(3), *[("88",) * 4] * 2])
    # The guard is placed 30 seconds after the stops went: the price falls before that.
    size, price = _INSTRUMENT.make_qty(1_000), _INSTRUMENT.make_price(D("88"))
    at = 4 * 3_600 * _SECOND + 10 * _SECOND
    engine.add_data([QuoteTick(_INSTRUMENT.id, price, price, size, size, at, at)])
    try:
        engine.run()
        held = _held(strategy)
        exits = [
            (o.side, o.status.name)
            for o in strategy.cache.orders()
            if o.order_type == OrderType.MARKET and o.side == OrderSide.SELL
        ]
    finally:
        engine.dispose()
    assert (held, exits) == ([], [(OrderSide.SELL, "FILLED")])


def test_a_shorts_stop_comes_back_where_it_was(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def go_short(s: _Watched, _ctx) -> None:
        s.submit_order(_market(s, OrderSide.SELL, "6"))

    def close_in_vain(s: _Watched, ctx) -> None:
        seen["before"] = _resting(s, ctx)
        _quarantine_now(s, ctx)
        _emergency_that_closes_nothing(s)
        _later(s, 3_601_000, "a-bar-later", lambda: seen.update(rests=_resting(s, ctx)))

    strategy = _Logged(
        _config(tmp_path), {}, {"position": D("110")}, {1: go_short, 3: close_in_vain}
    )
    strategy.declare_run_environment("testnet")
    strategy.declare_checkpoint_directory(directory)
    engine = _engine(strategy, _bars(7))
    try:
        engine.run()
        said = [line for line in strategy.said if "is not covered" in line]
    finally:
        engine.dispose()
    assert seen["before"] == seen["rests"] == [(D("6"), D("110.0"))]
    assert said and all("the stop price recorded for it" in line for line in said)


class _Handled(_Watched):
    """Another hand on the account trades past the strategy's own ``submit_order``."""

    def by_hand(self, side: OrderSide, quantity: str) -> None:
        NautilusStrategyCore.submit_order(self, _market(self, side, quantity))


def test_a_position_that_came_back_from_the_other_side_is_priced_from_its_average(
    tmp_path,
) -> None:
    """Quarantined all along: the long of the record is gone with the first fill through
    zero, and the long after the second one has nothing recorded."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def turn_over(s: _Handled, ctx) -> None:
        seen["before"] = _resting(s, ctx)
        s.by_hand(OrderSide.SELL, "8")
        _later(s, 1000, "back", lambda: s.by_hand(OrderSide.BUY, "4"))
        _later(s, 3_601_000, "a-bar-later", lambda: look(s, ctx))

    def look(s: _Handled, ctx) -> None:
        assert s._checkpoint.is_quarantined(ctx)
        seen["held"] = [p.signed_qty for p in s.cache.positions_open()]
        # A short's guard rests on the other side still: an open position's stops stay.
        seen["rests"] = [
            o.trigger_price.as_decimal()
            for o in (s.cache.order(order_id) for order_id in _slot_stops(s, ctx))
            if o.side == OrderSide.SELL
        ]

    strategy = _Handled(_config(tmp_path), _ENTER_AND_FAIL, _PRICES, {2: turn_over})
    strategy.declare_run_environment("testnet")
    strategy.declare_checkpoint_directory(directory)
    engine = _engine(strategy, _bars(6))
    try:
        engine.run()
    finally:
        engine.dispose()
    assert seen["before"] == [(D("6"), D("90.0"))]
    assert (seen["held"], seen["rests"]) == ([2.0], [D("80.1")])
