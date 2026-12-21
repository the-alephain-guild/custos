"""Closing a position whose slot stops are quarantined, and what is left when a runner's
flatten does not finish, on a real BacktestEngine.

A close the strategy builds itself is the one order that may go out for a quarantined
instrument besides a guard. A runner's order gate may take it and send it on only later,
which is played here by a ``submit_order`` that holds what it is given. What is asserted is
what the simulated venue did and still holds.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter.protective_slots import StopAction  # noqa: E402
from custos_toolkit_nautilus.adapter.strategy_core import BlockReason  # noqa: E402
from nautilus_trader.model import OrderSide, TimeInForce  # noqa: E402

from tests.toolkit.test_protective_checkpoint_cancels_on_engine import (  # noqa: E402
    _Pairs,
    _run,
    _two_instruments,
)
from tests.toolkit.test_protective_checkpoint_on_engine import (  # noqa: E402
    _engine,
    _private,
    _slot_stops,
)
from tests.toolkit.test_protective_quarantine_on_engine import (  # noqa: E402
    _ENTER_AND_FAIL,
    _QUARANTINED,
    _bars,
    _later,
    _quarantine_now,
    _section,
    _sent_since,
    _shut_down_flat,
    _Watched,
    _watched,
)
from tests.toolkit.test_protective_slots_on_engine import (  # noqa: E402
    _INSTRUMENT,
    _PRICES,
    _config,
    _enter,
)

D = Decimal
_MANUAL = (BlockReason.MANUAL, None)
_THE_CLOSE = [("MARKET", "SELL", "FILLED")]


def _holding(s: _Watched) -> list:
    """From now on a runner's gate takes every order, says so, and sends none on."""
    held: list = []
    s.submit_order = lambda order: held.append(order) or True
    return held


def _send_on(s: _Watched, held: list) -> list:
    """The gate is done holding: what it took goes through the strategy's own call."""
    del s.submit_order
    return [s.submit_order(order) for order in held]


def _market(s: _Watched, side: OrderSide, quantity: str):
    return s.order_factory.market(
        instrument_id=_INSTRUMENT.id,
        order_side=side,
        quantity=_INSTRUMENT.make_qty(D(quantity)),
        time_in_force=TimeInForce.IOC,
    )


def _held(s: _Watched) -> list[Decimal]:
    return [p.quantity.as_decimal() for p in s.cache.positions_open()]


def _known_before(s: _Watched, seen: dict) -> None:
    seen["before"] = {o.client_order_id for o in s.cache.orders()}


# ---- the closes the strategy builds ---------------------------------------------------------


def _contain(s: _Watched) -> None:
    """What a runner's breaker calls: no shutdown is declared for it."""
    s.close_all_positions_with_fallback(_INSTRUMENT.id)


def _flatten(s: _Watched) -> None:
    s.prepare_shutdown("flatten")
    s.close_all_positions_with_fallback(_INSTRUMENT.id)


_CLOSES: dict[str, Callable[[_Watched], None]] = {
    "containment": _contain,
    "an emergency close": lambda s: s.emergency_close(),
    "a flatten": _flatten,
}


@pytest.mark.parametrize("later", [False, True], ids=["at once", "sent on later"])
@pytest.mark.parametrize("close", _CLOSES.values(), ids=_CLOSES)
def test_a_plain_close_the_strategy_builds_goes_out(tmp_path, close, later) -> None:
    """The venue has refused the reduce-only form, so the close is an order like any other."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def ask(s: _Watched, ctx) -> None:
        _known_before(s, seen)
        ctx.order_tracker.record_reduce_only_refusal()
        if not later:
            close(s)
            return
        held = _holding(s)
        close(s)
        _later(s, 1, "sent-on", lambda: seen.update(answers=_send_on(s, held)))

    strategy = _watched(tmp_path, directory, _ENTER_AND_FAIL, {2: ask})
    engine = _engine(strategy, _bars(5))
    try:
        engine.run()
        sent, held = _sent_since(strategy, seen), _held(strategy)
        state, reasons = _section(directory, strategy).state, strategy.block_reasons
    finally:
        engine.dispose()
    assert (sent, held) == (_THE_CLOSE, [])
    assert not later or seen["answers"] == [None]
    assert state == "flat" and _QUARANTINED not in reasons


# What a strategy might send by itself while its position is being closed.
_OWN = {
    "all of it": lambda s: _market(s, OrderSide.SELL, "6"),
    "a part": lambda s: _market(s, OrderSide.SELL, "1"),
    "more than it": lambda s: _market(s, OrderSide.SELL, "9"),
    "an add": lambda s: _market(s, OrderSide.BUY, "1"),
    "a limit": lambda s: s.order_factory.limit(
        instrument_id=_INSTRUMENT.id,
        order_side=OrderSide.SELL,
        quantity=_INSTRUMENT.make_qty(6),
        price=_INSTRUMENT.make_price(D("100")),
    ),
}


@pytest.mark.parametrize("order", _OWN.values(), ids=_OWN)
@pytest.mark.parametrize("during", ["an emergency close", "a flatten", "no close"])
def test_a_close_under_way_gives_no_leave_to_the_strategys_own_orders(
    tmp_path, during, order
) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def ask(s: _Watched, _ctx) -> None:
        def own(*_args) -> None:
            seen["answer"] = s.submit_order(order(s))

        if during == "an emergency close":
            s._close_position_with_fallback = own
            s.emergency_close()
        else:
            if during == "a flatten":
                s.prepare_shutdown("flatten")
            own()
        seen["held"] = _held(s)

    strategy = _watched(tmp_path, directory, _ENTER_AND_FAIL, {2: ask})
    _run(_engine(strategy, _bars(4)))
    assert seen == {"answer": False, "held": [D("6")]}


def test_a_close_sent_on_when_less_is_held_is_refused_and_not_taken_for_sent(tmp_path) -> None:
    """It would turn the position over. The next one is for what is there, in the plain form
    again: the one attempt was not spent."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def ask(s: _Watched, ctx) -> None:
        ctx.order_tracker.record_reduce_only_refusal()
        held = _holding(s)
        _contain(s)
        seen["while held"] = (
            ctx.order_tracker.plain_close_submitted,
            len(ctx.order_tracker.close_order_ids),
        )
        s._venue_reduce("2")
        _later(s, 1, "sent-on", lambda: sent_on(s, ctx, held))

    def sent_on(s: _Watched, ctx, held: list) -> None:
        seen["held"] = _held(s)
        seen["answers"] = _send_on(s, held)
        seen["after"] = (
            ctx.order_tracker.plain_close_submitted,
            ctx.order_tracker.close_order_ids,
        )
        _known_before(s, seen)
        _contain(s)
        _later(s, 1, "look", lambda: seen.update(sent=_sent_since(s, seen), left=_held(s)))

    strategy = _Reduces(_config(tmp_path), _ENTER_AND_FAIL, _PRICES, {2: ask})
    strategy.declare_run_environment("testnet")
    strategy.declare_checkpoint_directory(directory)
    _run(_engine(strategy, _bars(5)))
    assert seen["while held"] == (True, 1)
    assert (seen["held"], seen["answers"], seen["after"]) == ([D("4")], [False], (False, []))
    assert (seen["sent"], seen["left"]) == (_THE_CLOSE, [])


class _Reduces(_Watched):
    """Can take some of its position off past its own ``submit_order``, as another hand on
    the account would."""

    def _venue_reduce(self, quantity: str) -> None:
        from custos_toolkit_nautilus.adapter.strategy_core import NautilusStrategyCore

        NautilusStrategyCore.submit_order(self, _market(self, OrderSide.SELL, quantity))


def test_two_closes_never_add_up_to_more_than_is_held(tmp_path) -> None:
    """The first is still working when the second one arrives."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def ask(s: _Watched, ctx) -> None:
        _known_before(s, seen)
        held = _holding(s)
        for _ in range(2):
            ctx.order_tracker.record_reduce_only_refusal()
            _contain(s)
            ctx.order_tracker.reset_close_rejects()
        seen["answers"] = _send_on(s, held)

    strategy = _watched(tmp_path, directory, _ENTER_AND_FAIL, {2: ask})
    engine = _engine(strategy, _bars(4))
    try:
        engine.run()
        sent, held = _sent_since(strategy, seen), _held(strategy)
    finally:
        engine.dispose()
    assert seen["answers"] == [None, False]
    assert (sent, held) == (_THE_CLOSE, [])


def test_a_close_sent_on_after_the_position_is_gone_opens_nothing(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def ask(s: _Watched, ctx) -> None:
        ctx.order_tracker.record_reduce_only_refusal()
        held = _holding(s)
        _contain(s)
        (position,) = s.cache.positions_open()
        s.close_position(position)  # reduce-only, NautilusTrader's own: it passes by the call
        _later(s, 1, "sent-on", lambda: late(s, ctx, held))

    def late(s: _Watched, ctx, held: list) -> None:
        # Quarantined again by then, flat as it is.
        _quarantine_now(s, ctx)
        seen["held"] = _held(s)
        seen["answers"] = _send_on(s, held)

    strategy = _watched(tmp_path, directory, _ENTER_AND_FAIL, {2: ask})
    engine = _engine(strategy, _bars(4))
    try:
        engine.run()
        seen["after"] = _held(strategy)
    finally:
        engine.dispose()
    assert seen == {"held": [], "answers": [False], "after": []}


def test_an_entry_refused_only_when_it_is_sent_on_is_taken_back(tmp_path) -> None:
    """The strategy was told that it went: what it reserved is returned, and no fill of it is
    waited for."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def hold(s: _Watched, _ctx) -> None:
        seen["held"] = _holding(s)

    def look(ctx) -> tuple:
        return (
            ctx.order_tracker.entry_order_id is not None,
            ctx.position_tracker.pending_signal is not None,
            ctx.allocated_capital > 0,
        )

    def sent_on(s: _Watched, ctx) -> None:
        seen["while held"] = look(ctx)
        _quarantine_now(s, ctx)
        seen["answers"] = _send_on(s, seen["held"])
        seen["after"] = look(ctx)

    strategy = _watched(tmp_path, directory, {0: _enter("600")}, {-1: hold, 1: sent_on})
    _run(_engine(strategy, _bars(4)))
    assert seen["while held"] == (True, True, True)
    assert (seen["answers"], seen["after"]) == ([False], (False, False, False))


def test_a_replacing_stop_refused_only_when_it_is_sent_on_leaves_the_slot_as_it_was(
    tmp_path,
) -> None:
    """Quarantined meanwhile, it is refused; the slot does not go on waiting for it."""
    seen: dict = {}

    def tighten(s: _Watched, ctx) -> None:
        held = _holding(s)
        seen["decision"] = s.protect(ctx, D("95")).action
        s._checkpoint.quarantine(ctx, "a test")
        seen["answers"] = _send_on(s, held[:1])
        seen["replacing"] = ctx.protective_slots.replacements()
        seen["tracked"] = held[0].client_order_id in ctx.protective_slots.tracked_order_ids()

    strategy = _Watched(_config(tmp_path), {0: _enter("600")}, _PRICES, {1: tighten})
    strategy.declare_run_environment("backtest", use_reduce_only=True)
    _run(_engine(strategy, _bars(3)))
    assert seen["decision"] is StopAction.REPLACE
    assert (seen["answers"], seen["replacing"], seen["tracked"]) == ([False], {}, False)


# ---- a flatten that does not finish -----------------------------------------------------------


def _flatten_and_cancel(s: _Watched) -> None:
    """A flatten as far as its cancels: the close is not asked for, or came to nothing."""
    s.prepare_shutdown("flatten")
    for order in s.cache.orders_open():
        s.cancel_order(order.client_order_id)


def _resting(s: _Watched, ctx) -> list[tuple[Decimal, Decimal]]:
    """What rests of the strategy's slot orders, guards among them."""
    stops = [s.cache.order(order_id) for order_id in _slot_stops(s, ctx)]
    return [(o.quantity.as_decimal(), o.trigger_price.as_decimal()) for o in stops]


_SCRIPTS = {"quarantined": _ENTER_AND_FAIL, "not quarantined": {0: _enter("600")}}
_scripts = pytest.mark.parametrize("script", _SCRIPTS.values(), ids=_SCRIPTS)


def _guarded_at(script) -> Decimal:
    """Where the position's stop comes back: a quarantined one's slot decides nothing, so
    with its stop gone the price is the one from the position's average."""
    return D("80.1") if script is _ENTER_AND_FAIL else D("90.0")


@_scripts
@pytest.mark.parametrize("answered", [True, False], ids=["cancelled", "cancels unanswered"])
def test_a_flatten_that_did_not_finish_leaves_a_stop_at_once(tmp_path, script, answered) -> None:
    """In the same call, for the whole position. What still has a cancel under way does not
    count, and nothing is asked for twice."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def shut_down(s: _Watched, ctx) -> None:
        _flatten_and_cancel(s)
        if answered:
            _later(s, 1000, "gives-up", lambda: give_up(s, ctx))
        else:
            give_up(s, ctx)

    def give_up(s: _Watched, ctx) -> None:
        _known_before(s, seen)
        s.shutdown_incomplete()
        seen["sent at once"] = [
            (o.order_type.name, o.quantity.as_decimal())
            for o in s.cache.orders()
            if o.client_order_id not in seen["before"]
        ]
        on_file = _section(directory, s)
        seen["on file"] = {
            o.order_id
            for o in (*on_file.orders, *on_file.guards)
            if not o.cancel_requested and o.state == "live"
        }
        _later(s, 1000, "look", lambda: seen.update(rests=_resting(s, ctx)))
        _later(s, 3 * 3_600_000, "hours-later", lambda: seen.update(later=_resting(s, ctx)))

    strategy = _watched(tmp_path, directory, script, {2: shut_down})
    engine = _engine(strategy, _bars(8))
    try:
        engine.run()
        held, reasons = _held(strategy), strategy.block_reasons
    finally:
        engine.dispose()
    assert seen["sent at once"] == [("STOP_MARKET", D("6"))]
    assert len(seen["on file"]) == 1
    assert seen["rests"] == seen["later"] == [(D("6"), _guarded_at(script))]
    assert held == [D("6")] and _MANUAL in reasons


@_scripts
def test_after_an_unfinished_flatten_the_stops_are_kept_up_and_nothing_is_decided(
    tmp_path, script
) -> None:
    """A stop that goes missing later is placed again on a bar. The strategy decides nothing,
    not even once an operator resumes it: the shutdown it was told of still stands."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {"decided": 0}

    def shut_down(s: _Watched, ctx) -> None:
        s.calculate_signal = lambda *_args: seen.update(decided=seen["decided"] + 1)
        _flatten_and_cancel(s)
        _later(s, 1000, "gives-up", lambda: s.shutdown_incomplete())
        _later(s, 2000, "lost", lambda: lose(s, ctx))
        _later(s, 3_601_000, "a-bar-later", lambda: seen.update(rests=_resting(s, ctx)))

    def lose(s: _Watched, ctx) -> None:
        for order_id in _slot_stops(s, ctx):
            s._venue_cancel_order(order_id, None, None)
        s.lift_block(BlockReason.QUARANTINED, _INSTRUMENT.id)
        s.resume()
        assert not s.is_paused

    strategy = _watched(tmp_path, directory, script, {2: shut_down})
    _run(_engine(strategy, _bars(8)))
    assert seen["rests"] == [(D("6"), _guarded_at(script))]
    assert seen["decided"] == 0


@_scripts
def test_a_second_flatten_cancels_and_closes(tmp_path, script) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def shut_down(s: _Watched, _ctx) -> None:
        _flatten_and_cancel(s)
        _later(s, 1000, "gives-up", lambda: s.shutdown_incomplete())
        _later(s, 2000, "again", lambda: _shut_down_flat(s, seen))

    strategy = _watched(tmp_path, directory, script, {2: shut_down})
    engine = _engine(strategy, _bars(6))
    try:
        engine.run()
        sent, held = _sent_since(strategy, seen), _held(strategy)
        left = [o.client_order_id for o in strategy.cache.orders_open()]
        state = _section(directory, strategy).state
    finally:
        engine.dispose()
    (stop, *rest) = seen["calls"]
    assert stop in seen["before"] and rest == ["close", "flat"]
    assert (sent, held, left, state) == (_THE_CLOSE, [], [], "flat")


@_scripts
def test_a_close_still_on_its_way_fills_beside_the_stop_put_back(tmp_path, script) -> None:
    """The runner gave up, and the close it had asked for lands after all: the position is
    closed once, and the stop put back meanwhile goes with it."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def shut_down(s: _Watched, ctx) -> None:
        ctx.order_tracker.record_reduce_only_refusal()
        _flatten_and_cancel(s)
        _later(s, 1000, "close", lambda: close(s, ctx))

    def close(s: _Watched, ctx) -> None:
        held = _holding(s)
        s.close_all_positions_with_fallback(_INSTRUMENT.id)
        del s.submit_order
        s.shutdown_incomplete()
        _known_before(s, seen)
        _later(s, 1000, "look", lambda: seen.update(rests=len(_slot_stops(s, ctx))))
        _later(s, 2000, "lands", lambda: seen.update(answer=s.submit_order(held[0])))

    strategy = _watched(tmp_path, directory, script, {2: shut_down})
    engine = _engine(strategy, _bars(6))
    try:
        engine.run()
        sent, held = _sent_since(strategy, seen), _held(strategy)
        left = [o.client_order_id for o in strategy.cache.orders_open()]
        reasons, state = strategy.block_reasons, _section(directory, strategy).state
    finally:
        engine.dispose()
    assert (seen["rests"], seen["answer"]) == (1, None)
    assert (sent, held, left, state) == (_THE_CLOSE, [], [], "flat")
    assert reasons == frozenset({_MANUAL})


@pytest.mark.parametrize("policy", [None, "preserve"])
def test_with_no_flatten_under_way_the_word_changes_nothing(tmp_path, policy) -> None:
    """A runner may say it whatever it had declared, and a strategy that was told of no
    shutdown goes on deciding."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {"decided": 0}

    def word(s: _Watched, ctx) -> None:
        if policy is not None:
            s.prepare_shutdown(policy)
        reasons, stops = s.block_reasons, _slot_stops(s, ctx)
        waits = {"position": s.clock.timestamp_ns() + 1}
        ctx.protective_slots.repair_deadlines.update(waits)
        _known_before(s, seen)
        s.shutdown_incomplete()
        s.shutdown_incomplete()
        seen["same"] = (s.block_reasons, _slot_stops(s, ctx)) == (reasons, stops)
        seen["waits"] = ctx.protective_slots.repair_deadlines == waits
        seen["sent"] = _sent_since(s, seen)

    def decide(s: _Watched, _ctx, _bar) -> None:
        seen["decided"] += 1

    strategy = _watched(tmp_path, directory, {0: _enter("600"), 3: decide}, {2: word})
    _run(_engine(strategy, _bars(6)))
    assert seen["same"] and seen["sent"] == []
    assert seen["waits"], "a refused stop is still given its time"
    assert seen["decided"] == (1 if policy is None else 0)


def test_a_preserving_shutdown_keeps_the_stops_up_until_the_end(tmp_path) -> None:
    """Between the word and the stop bars may still come, and a stop go missing."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def shut_down(s: _Watched, ctx) -> None:
        (stop,) = _slot_stops(s, ctx)
        s.prepare_shutdown("preserve")
        s._venue_cancel_order(stop, None, None)
        _later(s, 2 * 3_600_000, "later", lambda: seen.update(rests=_resting(s, ctx)))

    strategy = _watched(tmp_path, directory, {0: _enter("600")}, {2: shut_down})
    _run(_engine(strategy, _bars(8)))
    assert seen["rests"] == [(D("6"), D("90.0"))]


def test_a_flatten_under_way_is_not_disturbed_by_bars(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def shut_down(s: _Watched, _ctx) -> None:
        _known_before(s, seen)
        _flatten_and_cancel(s)
        upkeep, seen["kept up"] = s._protective_stops.maintain, 0

        def maintain(ctx) -> None:
            seen["kept up"] += 1
            upkeep(ctx)

        s._protective_stops.maintain = maintain
        _later(s, 3 * 3_600_000, "later", lambda: seen.update(sent=_sent_since(s, seen)))

    strategy = _watched(tmp_path, directory, {0: _enter("600")}, {2: shut_down})
    _run(_engine(strategy, _bars(8)))
    assert (seen["sent"], seen["kept up"]) == ([], 0)


def test_a_guard_refused_during_the_flatten_is_not_counted_on_after_it(tmp_path) -> None:
    """A runner's gate had taken it before the shutdown was declared and sent it on during
    it, when it was refused: it never went out, so the position is not covered."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def shut_down(s: _Watched, ctx) -> None:
        (stop,) = _slot_stops(s, ctx)
        s._venue_cancel_order(stop, None, None)
        held = _holding(s)
        s._protective_stops.maintain(ctx)
        seen["held"] = len(held)
        s.prepare_shutdown("flatten")
        seen["answers"] = _send_on(s, held)
        seen["counted on"] = ctx.protective_slots.guard_ids()
        s.shutdown_incomplete()
        _later(s, 1000, "look", lambda: seen.update(rests=_resting(s, ctx)))

    strategy = _watched(tmp_path, directory, _ENTER_AND_FAIL, {2: shut_down})
    _run(_engine(strategy, _bars(5)))
    assert (seen["held"], seen["answers"], seen["counted on"]) == (1, [False], [])
    assert seen["rests"] == [(D("6"), D("80.1"))]


@pytest.mark.parametrize("sent_on", [True, False], ids=["accepted", "never answered"])
def test_a_replacement_the_flatten_caught_half_way_ends_covered_once(tmp_path, sent_on) -> None:
    """Whether the replacing stop had taken over or was still unanswered, one stop for the
    whole position is what is left."""
    seen: dict = {}

    def tighten(s: _Watched, ctx) -> None:
        if sent_on:
            seen["decision"] = s.protect(ctx, D("95")).action
            _later(s, 1, "shutdown", lambda: shut_down(s, ctx))
            return
        held = _holding(s)
        seen["decision"] = s.protect(ctx, D("95")).action
        del s.submit_order
        assert len(held) == 1
        shut_down(s, ctx)

    def shut_down(s: _Watched, ctx) -> None:
        _flatten_and_cancel(s)
        s.shutdown_incomplete()
        _later(s, 60_000, "look", lambda: seen.update(rests=_resting(s, ctx)))
        _later(s, 60_001, "slots", lambda: seen.update(left=ctx.protective_slots.replacements()))

    strategy = _Watched(_config(tmp_path), {0: _enter("600")}, _PRICES, {1: tighten})
    strategy.declare_run_environment("backtest", use_reduce_only=True)
    _run(_engine(strategy, _bars(5)))
    assert seen["decision"] is StopAction.REPLACE
    assert seen["rests"] == [(D("6"), D("95.0") if sent_on else D("90.0"))]
    assert seen["left"] == {}


def test_a_stop_refused_after_the_word_is_tried_again_on_a_bar(tmp_path) -> None:
    """The close still counts against what may be reduced, a venue may say. The refusals
    before the shutdown hold nothing back, the ones after it are given their time."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def shut_down(s: _Watched, ctx) -> None:
        ctx.protective_slots.repair_deadlines["position"] = 10**20
        ctx.protective_slots.repair_deadlines["@guard"] = 10**20
        _flatten_and_cancel(s)
        _later(s, 1000, "gives-up", lambda: give_up(s, ctx))

    def give_up(s: _Watched, ctx) -> None:
        submit, seen["refused"] = s.submit_order, 0

        def refuse(order):
            seen["refused"] += 1
            return False

        s.submit_order = refuse
        s.shutdown_incomplete()
        s.submit_order = submit
        _later(s, 2 * 3_600_000, "later", lambda: seen.update(rests=_resting(s, ctx)))

    strategy = _watched(tmp_path, directory, {0: _enter("600")}, {2: shut_down})
    _run(_engine(strategy, _bars(8)))
    assert seen["refused"] == 1
    assert seen["rests"] == [(D("6"), D("90.0"))]


def test_one_instrument_that_cannot_be_covered_keeps_no_other_from_it(tmp_path) -> None:
    """Nor does its failure reach the runner, which is handling one already. What it had
    changed when it failed is not to be trusted: it is quarantined."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def shut_down(s: _Pairs, _ctx, _bar) -> None:
        _flatten_and_cancel(s)
        first, second = s._contexts.values()
        cover = s._protective_stops._cover

        def fails(ctx, name: str) -> None:
            if ctx is first:
                raise ValueError("no order could be built")
            cover(ctx, name)

        s._protective_stops._cover = fails
        s.shutdown_incomplete()
        _later(s, 1000, "look", lambda: look(s, first, second))

    def look(s: _Pairs, first, second) -> None:
        seen["rests"] = [_resting(s, first), _resting(s, second)]
        seen["reasons"] = s.block_reasons

    script = {
        ("BTC-USDT", 0): _enter("600"),
        ("ETH-USDT", 0): _enter("600"),
        ("ETH-USDT", 1): shut_down,
    }
    engine = _two_instruments(tmp_path, directory, script)
    _run(engine)
    # The first one's guard is priced from its average: its slot decides nothing now.
    assert seen["rests"] == [[(D("6"), D("80.1"))], [(D("6"), D("90.0"))]]
    assert seen["reasons"] == frozenset({_QUARANTINED, _MANUAL}), "the other one is not"


def test_the_directory_is_optional_for_all_of_it(tmp_path) -> None:
    """A run that keeps no file covers its position after a flatten all the same."""
    seen: dict = {}

    def shut_down(s: _Watched, ctx) -> None:
        _flatten_and_cancel(s)
        s.shutdown_incomplete()
        _later(s, 1000, "look", lambda: seen.update(rests=_resting(s, ctx)))

    strategy = _Watched(_config(tmp_path), {0: _enter("600")}, _PRICES, {2: shut_down})
    _run(_engine(strategy, _bars(5)))
    assert seen["rests"] == [(D("6"), D("90.0"))]
