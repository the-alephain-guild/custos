"""A flatten a runner gives up on after a start that never judged what it found, on a real
BacktestEngine.

The slots of such a strategy are empty, so nothing of theirs says what the position still
held needs. The strategy starts again in the middle of a run on the position and the stop
its first start left, fails, and a runner flattens and gives up. What is asserted is what
the simulated venue holds afterwards.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter.protective_checkpoint import (  # noqa: E402
    CHECKPOINT_NAME,
    SectionRecord,
    encode_checkpoint,
)
from custos_toolkit_nautilus.adapter.protective_order_ids import (  # noqa: E402
    parse_slot_order_id,
)
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode  # noqa: E402
from custos_toolkit_nautilus.adapter.strategy_core import NautilusStrategyCore  # noqa: E402

from tests.toolkit.test_protective_checkpoint_cancels_on_engine import (  # noqa: E402
    _Pairs,
    _run,
    _two_instruments,
)
from tests.toolkit.test_protective_checkpoint_on_engine import (  # noqa: E402
    _engine,
    _private,
    _read,
)
from tests.toolkit.test_protective_closes_on_engine import (  # noqa: E402
    _flatten_and_cancel,
    _held,
    _known_before,
    _resting,
)
from tests.toolkit.test_protective_failed_start_on_engine import (  # noqa: E402
    _BEFORE_THE_JUDGEMENT,
    _fail,
    _fail_to_start,
    _found,
    _nothing,
    _unjudged,
)
from tests.toolkit.test_protective_quarantine_on_engine import (  # noqa: E402
    _ENTER_AND_FAIL,
    _QUARANTINED,
    _bars,
    _later,
    _sent_since,
)
from tests.toolkit.test_protective_slots_on_engine import _INSTRUMENT, _enter  # noqa: E402
from tests.toolkit.test_protective_start_gate_on_engine import (  # noqa: E402
    _Logged,
    _start_again,
    _strategy,
)

D = Decimal
_ENTER = {0: _enter("600")}
# The entry is at 100 and its stop was at 90, which the file says. An emergency price is a
# tick inside the bound of 20%.
_RECORDED, _EMERGENCY = D("90.0"), D("80.1")
_IN_THE_HOOK = (_nothing, _fail)


def _ctx(s: _Logged):
    (ctx,) = s._contexts.values()
    return ctx


@pytest.mark.parametrize("answered", [True, False], ids=["cancelled", "cancels unanswered"])
@pytest.mark.parametrize("files", [True, False], ids=["a file", "no directory"])
@_unjudged
def test_what_a_given_up_flatten_leaves_open_gets_a_stop(tmp_path, place, files, answered) -> None:
    """For all of it, no looser than the file says its stop was."""
    directory = _private(tmp_path.resolve() / "checkpoint") if files else None
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        _fail_to_start(s, place)
        s.on_stop()  # as the engine does next
        _flatten_and_cancel(s)
        if answered:
            _later(s, 1000, "gives-up", lambda: give_up(s))
        else:
            give_up(s)

    def give_up(s: _Logged) -> None:
        _known_before(s, seen)
        s.shutdown_incomplete()
        seen["sent"] = [
            (o.quantity.as_decimal(), o.is_reduce_only)
            for o in s.cache.orders()
            if o.client_order_id not in seen["before"]
        ]
        _later(s, 1000, "look", lambda: seen.update(rests=_resting(s, _ctx(s))))

    strategy = _strategy(tmp_path, _ENTER, {1: start_again}, directory=directory)
    engine = _engine(strategy, _bars(5))
    try:
        engine.run()
        held, reasons = _held(strategy), strategy.block_reasons
    finally:
        engine.dispose()
    assert seen["sent"] == [(D("6"), True)]
    assert seen["rests"] == [(D("6"), _RECORDED if files else _EMERGENCY)]
    assert held == [D("6")] and _QUARANTINED in reasons


@pytest.mark.parametrize(
    ("script", "files"),
    [(_ENTER, True), (_ENTER_AND_FAIL, True), (_ENTER, False)],
    ids=["open on file", "quarantined on file", "no directory"],
)
@pytest.mark.parametrize("left", ["6", "4"], ids=["as it was", "smaller since"])
def test_a_stop_of_its_own_that_still_rests_counts(tmp_path, script, left, files) -> None:
    """The runner gave up before it had cancelled anything."""
    directory = _private(tmp_path.resolve() / "checkpoint") if files else None
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        _found(s, ctx, seen)
        _fail_to_start(s, _IN_THE_HOOK)
        if left != "6":
            NautilusStrategyCore.modify_order(s, seen["stop"], _INSTRUMENT.make_qty(D(left)))
        _later(s, 1000, "gives-up", lambda: give_up(s, _ctx(s)))

    def give_up(s: _Logged, set_up) -> None:
        s.prepare_shutdown("flatten")
        s.shutdown_incomplete()
        assert _ctx(s) is set_up, "what the failed start had set up is used"
        _later(s, 1000, "look", lambda: seen.update(rests=sorted(_resting(s, _ctx(s)))))

    strategy = _strategy(tmp_path, script, {2: start_again}, directory=directory)
    _run(_engine(strategy, _bars(5)))
    missing = [] if left == "6" else [(D("6") - D(left), _RECORDED)]
    assert seen["rests"] == [*missing, (D(left), _RECORDED)]


def _rewrite(directory, s: _Logged, change) -> None:
    """The file as another moment would have left it."""
    document = _read(directory, s)
    (directory / CHECKPOINT_NAME).write_bytes(encode_checkpoint(change(document)))


def test_a_stop_of_its_own_the_file_does_not_know_counts(tmp_path) -> None:
    """It went out while the file could not be written."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def without_orders(document):
        (section,) = document.sections
        return replace(document, sections=(replace(section, orders=()),))

    def start_again(s: _Logged, ctx) -> None:
        _rewrite(directory, s, without_orders)
        _fail_to_start(s, _IN_THE_HOOK)
        s.prepare_shutdown("flatten")
        s.shutdown_incomplete()
        _later(s, 1000, "look", lambda: seen.update(rests=_resting(s, _ctx(s))))

    strategy = _strategy(tmp_path, _ENTER, {1: start_again}, directory=directory)
    _run(_engine(strategy, _bars(4)))
    assert seen == {"rests": [(D("6"), _RECORDED)]}


def test_a_stop_the_file_says_was_being_cancelled_covers_nothing(tmp_path) -> None:
    """It rests still, and the cancel may yet reach it."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def being_cancelled(document):
        (section,) = document.sections
        orders = tuple(replace(order, cancel_requested=True) for order in section.orders)
        return replace(document, sections=(replace(section, orders=orders),))

    def start_again(s: _Logged, ctx) -> None:
        _rewrite(directory, s, being_cancelled)
        _fail_to_start(s, _IN_THE_HOOK)
        s.prepare_shutdown("flatten")
        s.shutdown_incomplete()
        _later(s, 1000, "look", lambda: seen.update(rests=_resting(s, _ctx(s))))

    strategy = _strategy(tmp_path, _ENTER, {1: start_again}, directory=directory)
    _run(_engine(strategy, _bars(4)))
    assert seen == {"rests": [(D("6"), _RECORDED)] * 2}


def test_a_position_the_file_has_no_order_of_is_numbered_above_every_other(tmp_path) -> None:
    """The file has the instrument flat and a cycle of another one ahead of the clock."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def flat_and_ahead(document):
        (section,) = document.sections
        seen["ahead"] = section.cycle + 100_000_000_000
        flat = SectionRecord(instrument_id=section.instrument_id, state="flat")
        return replace(document, cycle_floor=seen["ahead"], sections=(flat,))

    def start_again(s: _Logged, ctx) -> None:
        _rewrite(directory, s, flat_and_ahead)
        _fail_to_start(s, _IN_THE_HOOK)
        _known_before(s, seen)
        _flatten_and_cancel(s)
        _later(s, 1000, "gives-up", lambda: give_up(s))

    def give_up(s: _Logged) -> None:
        s.shutdown_incomplete()
        (sent,) = [o for o in s.cache.orders() if o.client_order_id not in seen["before"]]
        seen["cycle"] = parse_slot_order_id(str(sent.client_order_id)).cycle

    strategy = _strategy(tmp_path, _ENTER, {1: start_again}, directory=directory)
    _run(_engine(strategy, _bars(4)))
    assert seen["cycle"] > seen["ahead"]


def test_what_the_failed_start_had_quarantined_already_stays_as_it_is(tmp_path) -> None:
    """A recovery that failed half way did so by itself, and the file says why."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        _fail_to_start(s, _BEFORE_THE_JUDGEMENT["the recovery"])
        seen["before"] = s._checkpoint.quarantined_section(_ctx(s)).quarantine_reason
        s.prepare_shutdown("flatten")
        s.shutdown_incomplete()
        seen["after"] = s._checkpoint.quarantined_section(_ctx(s)).quarantine_reason

    strategy = _strategy(tmp_path, _ENTER, {1: start_again}, directory=directory)
    _run(_engine(strategy, _bars(4)))
    assert seen["before"] == seen["after"] and "judged" not in seen["after"]


def test_a_start_that_failed_before_it_knew_its_instruments_is_covered_too(tmp_path) -> None:
    """The directory could not be opened, which is the first thing a start does: the file was
    not read either."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def start_again(s: _Logged, _ctx_before) -> None:
        s._contexts.clear()  # as a new process has it
        directory.chmod(0o777)
        with pytest.raises(Exception, match="writable by group or others"):
            _start_again(s, _nothing)
        directory.chmod(0o700)
        s.on_stop()
        seen["known"] = len(s._contexts)
        _flatten_and_cancel(s)
        _later(s, 1000, "gives-up", lambda: give_up(s))

    def give_up(s: _Logged) -> None:
        s.shutdown_incomplete()
        _later(s, 1000, "look", lambda: seen.update(rests=_resting(s, _ctx(s))))

    strategy = _strategy(tmp_path, _ENTER, {1: start_again}, directory=directory)
    _run(_engine(strategy, _bars(5)))
    assert seen == {"known": 0, "rests": [(D("6"), _EMERGENCY)]}


def test_what_the_file_says_counts_also_where_no_instrument_was_set_up(tmp_path) -> None:
    """The file was read, and the next step of the start failed. The stop is numbered above
    everything the file knows: an id used before, done or not, never comes back."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def start_again(s: _Logged, _ctx_before) -> None:
        s._contexts.clear()
        s._filter_coordinator.init_global = _fail
        with pytest.raises(RuntimeError, match="the start failed"):
            _start_again(s, _nothing)
        _known_before(s, seen)
        seen["known"] = len(s._contexts)
        _flatten_and_cancel(s)
        _later(s, 1000, "gives-up", lambda: give_up(s))

    def give_up(s: _Logged) -> None:
        s.shutdown_incomplete()
        section = s._checkpoint.section_at_start(_ctx(s))
        (sent,) = [o for o in s.cache.orders() if o.client_order_id not in seen["before"]]
        parsed = parse_slot_order_id(str(sent.client_order_id))
        seen["same cycle"] = parsed.cycle == section.cycle
        seen["above"] = parsed.sequence >= section.next_sequence
        _later(s, 1000, "look", lambda: seen.update(rests=_resting(s, _ctx(s))))

    strategy = _strategy(tmp_path, _ENTER, {1: start_again}, directory=directory)
    _run(_engine(strategy, _bars(5)))
    assert (seen["known"], seen["rests"]) == (0, [(D("6"), _RECORDED)])
    assert (seen["same cycle"], seen["above"]) == (True, True)


@pytest.mark.parametrize("fails", ["to be read", "to be set up"])
def test_one_instrument_that_cannot_be_held_keeps_no_other_from_it(tmp_path, fails) -> None:
    seen: dict = {}

    def shut_down(s: _Pairs, _ctx_before, _bar) -> None:
        _, second = s._contexts.values()
        if fails == "to be set up":
            s._contexts.clear()
            s._filter_coordinator.init_global = _fail
        with pytest.raises(RuntimeError, match="the start failed"):
            _start_again(s, _fail)
        _flatten_and_cancel(s)
        recovery, pairs = s._protective_stops.recovery, s._pair_context_coordinator
        look_at, make = recovery._venue_state, pairs.create_context

        def venue_state(ctx, section):
            if ctx.pair == "BTC-USDT":
                raise ValueError("the cache could not be read")
            return look_at(ctx, section)

        def create_context(pair: str):
            if pair == "BTC-USDT":
                raise ValueError("no such instrument")
            return make(pair)

        if fails == "to be read":
            recovery._venue_state = venue_state
        else:
            pairs.create_context = create_context
        s.shutdown_incomplete()
        _later(s, 1000, "look", lambda: seen.update(rests=_resting(s, second)))

    script = {
        ("BTC-USDT", 0): _enter("600"),
        ("ETH-USDT", 0): _enter("600"),
        ("ETH-USDT", 1): shut_down,
    }
    directory = _private(tmp_path.resolve() / "checkpoint")
    _run(_two_instruments(tmp_path, directory, script))
    assert seen["rests"] == [(D("6"), _RECORDED)]


@pytest.mark.parametrize("why", ["the position is gone", "in another mode", "nothing was given up"])
def test_no_stop_is_placed_where_none_is_due(tmp_path, why) -> None:
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        _fail_to_start(s, _IN_THE_HOOK)
        if why == "nothing was given up":
            for order in s.cache.orders_open():
                s._venue_cancel_order(order.client_order_id, None, None)
        else:
            _flatten_and_cancel(s)
        if why == "the position is gone":
            s.close_all_positions_with_fallback(_INSTRUMENT.id)
        _later(s, 1000, "gives-up", lambda: give_up(s))

    def give_up(s: _Logged) -> None:
        _known_before(s, seen)
        mode = s._mode
        if why == "in another mode":
            s._mode = SLTPMode.EXCHANGE
        s.shutdown_incomplete()
        s._mode = mode
        seen["sent"], seen["quarantined"] = _sent_since(s, seen), _QUARANTINED in s.block_reasons

    strategy = _strategy(tmp_path, _ENTER, {1: start_again})
    _run(_engine(strategy, _bars(4)))
    assert (seen["sent"], seen["quarantined"]) == ([], False)


def test_what_was_held_for_the_failed_start_ends_with_a_reset(tmp_path) -> None:
    """No start had judged the position: the next one does, by the file."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        _fail_to_start(s, _IN_THE_HOOK)
        s.prepare_shutdown("flatten")
        s.shutdown_incomplete()
        seen["given up"] = _QUARANTINED in s.block_reasons
        _start_again(s, _nothing)
        seen["started"] = _QUARANTINED in s.block_reasons

    strategy = _strategy(tmp_path, _ENTER, {1: start_again}, directory=directory)
    _run(_engine(strategy, _bars(4)))
    assert seen == {"given up": True, "started": False}
