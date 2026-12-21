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
    _run,
)
from tests.toolkit.test_protective_checkpoint_on_engine import (  # noqa: E402
    _engine,
    _private,
)
from tests.toolkit.test_protective_quarantine_on_engine import (  # noqa: E402
    _ENTER_AND_FAIL,
    _QUARANTINED,
    _bars,
    _later,
    _quarantine_now,
    _section,
    _sent_since,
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
