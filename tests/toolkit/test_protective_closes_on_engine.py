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
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode  # noqa: E402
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
_SCRIPTS = {"quarantined": _ENTER_AND_FAIL, "not quarantined": {0: _enter("600")}}
_scripts = pytest.mark.parametrize("script", _SCRIPTS.values(), ids=_SCRIPTS)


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


@_scripts
def test_a_close_sent_on_when_less_is_held_is_refused_and_not_taken_for_sent(
    tmp_path, script
) -> None:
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

    strategy = _Reduces(_config(tmp_path), script, _PRICES, {2: ask})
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


# The price falls through the stop at 90.
_THROUGH_THE_STOP = ("100", "100", "85", "85")


@_scripts
def test_a_close_sent_on_after_the_stop_closed_the_position_opens_nothing(tmp_path, script) -> None:
    """The stop fills while a runner's gate still has the close. That ends a quarantine by
    itself, and an instrument that never was quarantined is no different: the close is an
    order like any other by then, and would sell what nobody holds."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def ask(s: _Watched, ctx) -> None:
        (seen["stop"],) = _slot_stops(s, ctx)
        ctx.order_tracker.record_reduce_only_refusal()
        seen["asked"] = _holding(s)
        _contain(s)

    def late(s: _Watched, _ctx) -> None:
        seen["the stop"] = s.cache.order(seen["stop"]).status.name
        seen["held"], seen["reasons"] = _held(s), s.block_reasons
        seen["answers"] = _send_on(s, seen["asked"])

    strategy = _watched(tmp_path, directory, script, {2: ask, 4: late})
    # The bar of index 3 takes the price through the stop.
    engine = _engine(strategy, [*_bars(4), _THROUGH_THE_STOP, *[("85",) * 4] * 2])
    try:
        engine.run()
        after = [p.signed_qty for p in strategy.cache.positions_open()]
    finally:
        engine.dispose()
    assert (seen["the stop"], seen["held"], seen["reasons"]) == ("FILLED", [], frozenset())
    assert (seen["answers"], after) == ([False], [])


def test_a_close_sent_on_after_a_flatten_given_up_already_left_opens_nothing(tmp_path) -> None:
    """The price is through the stop when the runner gives up, so the position leaves at the
    market in that call, and the close the runner had asked for comes after it."""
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
        ctx.protective_slots.see_price(D("85"), s.clock.timestamp_ns())
        s.shutdown_incomplete()
        _later(s, 1000, "lands", lambda: lands(s, held))

    def lands(s: _Watched, held: list) -> None:
        seen["held"], seen["answer"] = _held(s), s.submit_order(held[0])

    strategy = _watched(tmp_path, directory, {0: _enter("600")}, {2: shut_down})
    engine = _engine(strategy, _bars(6))
    try:
        engine.run()
        after = [p.signed_qty for p in strategy.cache.positions_open()]
    finally:
        engine.dispose()
    assert seen == {"held": [], "answer": False} and after == []


def test_a_close_in_a_list_gets_no_leave_for_a_quarantined_instrument(tmp_path) -> None:
    """Several in one list would each be measured against the whole position."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def ask(s: _Watched, ctx) -> None:
        ctx.order_tracker.record_reduce_only_refusal()
        held = _holding(s)
        _contain(s)
        del s.submit_order
        seen["answer"] = s.submit_order_list(held)
        seen["after"] = (
            ctx.order_tracker.plain_close_submitted,
            ctx.order_tracker.close_order_ids,
        )
        _later(s, 1, "look", lambda: seen.update(held=_held(s)))

    strategy = _watched(tmp_path, directory, _ENTER_AND_FAIL, {2: ask})
    _run(_engine(strategy, _bars(4)))
    assert seen == {"answer": False, "after": (False, []), "held": [D("6")]}


@pytest.mark.parametrize("built", ["_close_order_built", "_exit_order_built"])
def test_plain_closes_in_one_list_never_open_the_other_side(tmp_path, built) -> None:
    """With nothing quarantined. Each is less than what is held, both together are more, and
    neither is working yet when the other is looked at. One by one they are measured."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def ask(s: _Watched, _ctx) -> None:
        def closes() -> list:
            orders = [_market(s, OrderSide.SELL, "4") for _ in range(2)]
            for order in orders:
                getattr(s, built)(order)
            return orders

        seen["a list"] = s.submit_order_list(closes())
        seen["held"] = _held(s)
        seen["one by one"] = [s.submit_order(order) for order in closes()]

    strategy = _watched(tmp_path, directory, {0: _enter("600")}, {2: ask})
    engine = _engine(strategy, _bars(4))
    try:
        engine.run()
        left = [p.signed_qty for p in strategy.cache.positions_open()]
    finally:
        engine.dispose()
    assert seen == {"a list": False, "held": [D("6")], "one by one": [None, False]}
    assert left == [2.0]


def _reservation(ctx) -> tuple[bool, bool, bool]:
    """What an entry on its way holds: its order, its signal and its capital."""
    return (
        ctx.order_tracker.entry_order_id is not None,
        ctx.position_tracker.pending_signal is not None,
        ctx.allocated_capital > 0,
    )


@pytest.mark.parametrize("call", ["one by one", "as a list"])
def test_an_entry_refused_only_when_it_is_sent_on_is_taken_back(tmp_path, call) -> None:
    """The strategy was told that it went: what it reserved is returned, and no fill of it is
    waited for."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def hold(s: _Watched, _ctx) -> None:
        seen["held"] = _holding(s)

    def sent_on(s: _Watched, ctx) -> None:
        seen["while held"] = _reservation(ctx)
        _quarantine_now(s, ctx)
        if call == "as a list":
            del s.submit_order
            seen["answers"] = [s.submit_order_list(seen["held"])]
        else:
            seen["answers"] = _send_on(s, seen["held"])
        seen["after"] = _reservation(ctx)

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


# Where the position's stop comes back. A quarantined one's slot decides nothing, but the
# file has the price.
_WHERE_IT_WAS = D("90.0")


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
    assert seen["rests"] == seen["later"] == [(D("6"), _WHERE_IT_WAS)]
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
    assert seen["rests"] == [(D("6"), _WHERE_IT_WAS)]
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
    assert seen["rests"] == [(D("6"), _WHERE_IT_WAS)]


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
    assert seen["rests"] == [[(D("6"), _WHERE_IT_WAS)]] * 2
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


# ---- a slot order sent on after its slot forgot it ---------------------------------------------


@_scripts
@pytest.mark.parametrize("how", ["a bar", "a flatten given up"])
def test_a_slot_order_its_slot_forgot_does_not_go_out_beside_the_one_in_its_place(
    tmp_path, script, how
) -> None:
    """A runner's gate still has the first one when the slot looks again: nothing of it is
    at the venue, so another is asked for. All arrive, and one stop is what rests."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def lose_the_stop(s: _Watched, ctx) -> None:
        for order_id in _slot_stops(s, ctx):
            s._venue_cancel_order(order_id, None, None)
        _later(s, 1, "ask", lambda: ask(s, ctx))

    def ask(s: _Watched, ctx) -> None:
        held = _holding(s)
        s._protective_stops.maintain(ctx)
        if how == "a bar":
            s.clock.set_time_alert_ns(
                "a-minute-later",
                s.clock.timestamp_ns() + 60_000_000_000,
                callback=lambda _event: again(s, ctx, held),
            )
        else:
            s.prepare_shutdown("flatten")
            s.shutdown_incomplete()
            send(s, ctx, held)

    def again(s: _Watched, ctx, held: list) -> None:
        s._protective_stops.maintain(ctx)
        send(s, ctx, held)

    def send(s: _Watched, ctx, held: list) -> None:
        seen["asked for"] = len(held)
        seen["answers"] = _send_on(s, held)
        seen["known"] = [str(o) for o in ctx.protective_slots.tracked_order_ids()]
        seen["second"] = str(held[-1].client_order_id)
        _later(s, 1, "look", lambda: seen.update(rests=[q for q, _ in _resting(s, ctx)]))

    strategy = _watched(tmp_path, directory, script, {2: lose_the_stop})
    _run(_engine(strategy, _bars(4)))
    *earlier, last = seen["answers"]
    assert seen["asked for"] >= 2 and set(earlier) == {False} and last is None
    assert seen["known"] == [seen["second"]], "the refusal takes nothing from the other"
    assert seen["rests"] == [D("6")]


# ---- what a flatten and its end leave alone ------------------------------------------------------


def test_neither_a_fill_nor_a_timer_places_a_stop_during_a_flatten(tmp_path) -> None:
    """An entry on its way when the shutdown is declared fills into a position whose stop is
    being cancelled, and the check of the coverage an earlier fill had armed comes due. No
    stop is even asked for: a runner's order gate would reserve for it."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def add(s: _Watched, ctx) -> None:
        s.submit_order(_market(s, OrderSide.BUY, "2"))
        _later(s, 900, "shutdown", lambda: shut_down(s, ctx))

    def shut_down(s: _Watched, ctx) -> None:
        s.submit_order(_market(s, OrderSide.BUY, "1"))
        ctx.protective_slots.repair_deadlines.clear()
        cover, start = s._protective_stops._cover, s.clock.timestamp_ns()
        seen["looked at"] = []

        def looked(of, name: str) -> None:
            seen["looked at"].append((s.clock.timestamp_ns() - start) // 1_000_000)
            cover(of, name)

        s._protective_stops._cover = looked
        submit, seen["asked for"] = s.submit_order, []

        def asked(order):
            seen["asked for"].append(order.order_type.name)
            return submit(order)

        s.submit_order = asked
        _shut_down_flat(s, seen, every_ms=500)

    strategy = _watched(tmp_path, directory, {0: _enter("600")}, {2: add})
    engine = _engine(strategy, _bars(5))
    try:
        engine.run()
        sent, held = _sent_since(strategy, seen), _held(strategy)
        reasons = strategy.block_reasons
    finally:
        engine.dispose()
    assert 100 in seen["looked at"], "the timer came due before the close"
    assert seen["asked for"] == []
    assert (sent, held) == (_THE_CLOSE, []) and _QUARANTINED not in reasons
    assert seen["calls"][-2:] == ["close", "flat"]


@pytest.mark.parametrize("resumed", [False, True])
def test_new_risk_stays_paused_once_a_flatten_was_given_up(tmp_path, resumed) -> None:
    """Also where somebody had resumed the strategy during the flatten."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def shut_down(s: _Watched, _ctx) -> None:
        _flatten_and_cancel(s)
        if resumed:
            s.resume()
        seen["before"] = s.block_reasons
        s.shutdown_incomplete()
        seen["after"], seen["policy"] = s.block_reasons, s._shutdown_position_policy

    strategy = _watched(tmp_path, directory, {0: _enter("600")}, {2: shut_down})
    _run(_engine(strategy, _bars(4)))
    assert seen["before"] == (frozenset() if resumed else frozenset({_MANUAL}))
    assert (seen["after"], seen["policy"]) == (frozenset({_MANUAL}), "preserve")


def test_in_another_mode_a_flatten_given_up_places_no_slot_stop(tmp_path) -> None:
    """There the slots protect nothing, whatever they may hold. What that mode rests on
    the venue itself is put back (test_shutdown_protection_repair.py); none of it is a
    slot's."""
    from custos_toolkit_nautilus.adapter.protective_order_ids import parse_slot_order_id

    seen: dict = {}

    def shut_down(s: _Watched, _ctx) -> None:
        _flatten_and_cancel(s)
        _known_before(s, seen)
        mode, s._mode = s._mode, SLTPMode.EXCHANGE
        s.shutdown_incomplete()
        s._mode = mode
        seen["slot_orders"] = [
            str(o.client_order_id)
            for o in s.cache.orders()
            if o.client_order_id not in seen["before"]
            and parse_slot_order_id(str(o.client_order_id)) is not None
        ]
        seen["policy"] = s._shutdown_position_policy

    strategy = _Watched(_config(tmp_path), {0: _enter("600")}, _PRICES, {2: shut_down})
    _run(_engine(strategy, _bars(4)))
    assert (seen["slot_orders"], seen["policy"]) == ([], "preserve")
