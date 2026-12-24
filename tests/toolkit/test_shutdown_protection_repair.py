"""While a shutdown preserves a position, what is missing of its stops at the venue is put
back, in every mode that rests one there, through a real BacktestEngine.

Bars are an hour apart, so a stop put back within seconds was put back by the repair's own
timer, not by a bar. The venue losing a stop is played by cancelling it; a runner's order
gate refusing every stop is played by a wrapper on the strategy's ``submit_order``.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

pytest.importorskip("nautilus_trader")

from nautilus_trader.model import OrderType, Quantity  # noqa: E402

from tests.toolkit._shutdown_engine import (  # noqa: E402
    Recorded,
    mode_config,
    repair_timers,
    resting_stops,
    seconds_after,
    stops,
)
from tests.toolkit.test_protective_checkpoint_on_engine import _engine  # noqa: E402
from tests.toolkit.test_protective_quarantine_on_engine import _bars, _later  # noqa: E402
from tests.toolkit.test_protective_slots_on_engine import _PRICES, _enter  # noqa: E402

_MODES = ["exchange", "hybrid", "native_trailing", "strategy"]
_EXCHANGE_MODES = ["exchange", "hybrid", "native_trailing"]


def _strategy(tmp_path, mode: str, after: dict) -> Recorded:
    config = mode_config(tmp_path, mode, trailing_pct="0.01")
    return Recorded(config, {0: _enter("600")}, _PRICES, after)


def _run(strategy: Recorded, bars: int = 4) -> None:
    engine = _engine(strategy, _bars(bars))
    try:
        engine.run()
    finally:
        engine.dispose()


def _lose_the_stops(s, ctx) -> list:
    """The venue drops every stop of the instrument."""
    lost = resting_stops(s, ctx)
    for order in lost:
        s.cancel_order(order)
    return lost


def _covered(s, ctx) -> Decimal:
    return sum((o.leaves_qty.as_decimal() for o in resting_stops(s, ctx)), start=Decimal("0"))


def _held(s, ctx) -> Decimal:
    return sum(
        (p.quantity.as_decimal() for p in s.cache.positions_open(instrument_id=ctx.instrument_id)),
        start=Decimal("0"),
    )


# ---- a stop lost after the position was covered -------------------------------------------


@pytest.mark.parametrize("mode", _MODES)
def test_a_stop_lost_while_preserving_is_put_back_a_second_later(tmp_path, mode) -> None:
    seen: dict = {}

    def preserve_and_lose(s, ctx) -> None:
        s.prepare_shutdown("preserve")
        seen["start"] = s.clock.timestamp_ns()
        seen["lost"] = {o.client_order_id for o in _lose_the_stops(s, ctx)}
        _later(s, 5_000, "look", lambda: look(s, ctx))

    def look(s, ctx) -> None:
        seen["new"] = [o for o in stops(s, ctx) if o.client_order_id not in seen["lost"]]
        seen["covered"], seen["held"] = _covered(s, ctx), _held(s, ctx)
        seen["timers"] = repair_timers(s)

    _run(_strategy(tmp_path, mode, {2: preserve_and_lose}))
    assert seen["lost"], "a stop rested before"
    assert seen["new"], "the stop is put back"
    assert [seconds_after(seen["start"], o.ts_init) for o in seen["new"]] == [Decimal("1")]
    assert seen["covered"] == seen["held"] == Decimal("6")
    assert seen["timers"] == [], "covered again: nothing is looked at any more"


@pytest.mark.parametrize("mode", _MODES)
def test_nothing_is_put_back_while_the_runner_flattens(tmp_path, mode) -> None:
    seen: dict = {}

    def flatten_and_lose(s, ctx) -> None:
        s.prepare_shutdown("flatten")
        seen["lost"] = {o.client_order_id for o in _lose_the_stops(s, ctx)}
        s.repair_protection()
        _later(s, 30_000, "look", lambda: look(s, ctx))

    def look(s, ctx) -> None:
        s.repair_protection()
        seen["new"] = [o for o in stops(s, ctx) if o.client_order_id not in seen["lost"]]
        seen["timers"] = repair_timers(s)

    _run(_strategy(tmp_path, mode, {2: flatten_and_lose}))
    assert seen["lost"]
    assert seen["new"] == []
    assert seen["timers"] == []


# ---- a flatten the runner gave up ---------------------------------------------------------


@pytest.mark.parametrize("mode", _MODES)
def test_a_flatten_given_up_puts_the_stops_back_at_once_whatever_was_pending(
    tmp_path, mode
) -> None:
    """A repair a moment before set its next time ten seconds ahead, and the bar's own
    rebuild interval and the slot cooldowns are still running: none of them holds back what
    the runner's giving up asks for. During the flatten itself nothing is placed."""
    seen: dict = {}

    def preserve_and_lose(s, ctx) -> None:
        s.prepare_shutdown("preserve")
        seen["start"] = s.clock.timestamp_ns()
        seen["lost"] = {o.client_order_id for o in _lose_the_stops(s, ctx)}
        _later(s, 2_000, "flatten", lambda: flatten(s, ctx))
        _later(s, 3_000, "give-up", lambda: give_up(s, ctx))
        _later(s, 8_000, "look", lambda: look(s, ctx))

    def flatten(s, ctx) -> None:
        put_back = [o for o in stops(s, ctx) if o.client_order_id not in seen["lost"]]
        seen["put_back"] = [seconds_after(seen["start"], o.ts_init) for o in put_back]
        s.prepare_shutdown("flatten")
        seen["lost"] |= {o.client_order_id for o in _lose_the_stops(s, ctx)}

    def give_up(s, ctx) -> None:
        now = s.clock.timestamp_ns()
        assert s._shutdown_repair.next_submit_ns(ctx.instrument_id) > now, "a repair was paced"
        ctx.exchange_sl_rebuild_deadline_ns = now + 60_000_000_000
        ctx.native_trailing_rebuild_deadline_ns = now + 60_000_000_000
        for name in [slot.name for slot in ctx.protective_slots.all_slots()]:
            ctx.protective_slots.repair_deadlines[name] = now + 30_000_000_000
        s.shutdown_incomplete()

    def look(s, ctx) -> None:
        seen["new"] = [o for o in stops(s, ctx) if o.client_order_id not in seen["lost"]]
        seen["covered"], seen["held"] = _covered(s, ctx), _held(s, ctx)

    _run(_strategy(tmp_path, mode, {2: preserve_and_lose}))
    assert seen["put_back"] == [Decimal("1")], "the event's repair, before the flatten"
    placed = [seconds_after(seen["start"], o.ts_init) for o in seen["new"]]
    assert placed == [Decimal("3")], "at the give-up itself, and nothing during the flatten"
    assert seen["covered"] == seen["held"] == Decimal("6")


# ---- a runner's gate that refuses every stop ----------------------------------------------


def _refuse_stops(s, attempts: list[int]):
    """A gate in front of the strategy that refuses every stop and lets the rest through."""
    inner = s.submit_order

    def submit_order(order, *args, **kwargs):
        if order.order_type in (OrderType.STOP_MARKET, OrderType.TRAILING_STOP_MARKET):
            attempts.append(s.clock.timestamp_ns())
            return False
        return inner(order, *args, **kwargs)

    s.submit_order = submit_order


def _expected_attempts(within_s: int) -> list[Decimal]:
    gaps = [10, 10, 10, 20, 40, 80, 160, 300]
    times, at, n = [Decimal("0")], 0, 0
    while True:
        at += gaps[min(n, len(gaps) - 1)]
        n += 1
        if at >= within_s:
            return times
        times.append(Decimal(at))


@pytest.mark.parametrize("mode", _MODES)
def test_stops_refused_before_they_leave_are_tried_again_with_a_growing_interval(
    tmp_path, mode
) -> None:
    """Over an hour of a gate refusing every stop, with the runner polling every 200 ms for
    the first minute: ten seconds three times, then 20, 40, 80, 160 and 300 seconds, and 300
    after that. Polling sends nothing between them."""
    attempts: list[int] = []
    seen: dict = {}

    def preserve_and_lose(s, ctx) -> None:
        s.prepare_shutdown("preserve")
        _refuse_stops(s, attempts)
        _lose_the_stops(s, ctx)
        poll(s, 300)

    def poll(s, left: int) -> None:
        s.repair_protection()
        if left:
            _later(s, 200, f"poll-{left}", lambda: poll(s, left - 1))
        else:
            seen["timers"] = repair_timers(s)

    _run(_strategy(tmp_path, mode, {2: preserve_and_lose}), bars=6)
    assert attempts, "the gate was asked"
    relative = [seconds_after(attempts[0], at) for at in attempts]
    within = [at for at in relative if at < 3600]
    assert within == _expected_attempts(3600)
    assert len(seen["timers"]) == 1


# ---- what the venue still holds of a stop is what covers ----------------------------------


@pytest.mark.parametrize("mode", _EXCHANGE_MODES)
def test_a_stop_the_venue_shrank_is_topped_up_by_exactly_the_gap(tmp_path, mode) -> None:
    """A stop modified down from 6 to 4: while the modification is unanswered the venue
    still holds 6 and nothing is added; once it is answered, a stop for the missing 2, at
    the look the unanswered repair set ten seconds ahead."""
    seen: dict = {}

    def preserve_and_shrink(s, ctx) -> None:
        s.prepare_shutdown("preserve")
        seen["start"] = s.clock.timestamp_ns()
        (stop,) = resting_stops(s, ctx)
        seen["stop"] = stop.client_order_id
        s.modify_order(stop.client_order_id, quantity=Quantity.from_str("4.000"))
        seen["pending"] = s.cache.order(stop.client_order_id).is_pending_update
        s.repair_protection()
        seen["while_pending"] = [o.client_order_id for o in stops(s, ctx)]
        _later(s, 12_000, "look", lambda: look(s, ctx))

    def look(s, ctx) -> None:
        seen["shrunk_to"] = s.cache.order(seen["stop"]).quantity.as_decimal()
        added = [o for o in stops(s, ctx) if o.client_order_id not in seen["while_pending"]]
        seen["added"] = [o.quantity.as_decimal() for o in added]
        seen["added_at"] = [seconds_after(seen["start"], o.ts_init) for o in added]
        seen["covered"], seen["held"] = _covered(s, ctx), _held(s, ctx)

    _run(_strategy(tmp_path, mode, {2: preserve_and_shrink}))
    assert seen["pending"], "the modification was unanswered when the repair looked"
    assert seen["while_pending"] == [seen["stop"]]
    assert seen["shrunk_to"] == Decimal("4")
    assert seen["added"] == [Decimal("2")]
    assert seen["added_at"] == [Decimal("10")]
    assert seen["covered"] == seen["held"] == Decimal("6")
