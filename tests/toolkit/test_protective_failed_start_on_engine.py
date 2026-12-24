"""A start that fails with a position at the venue, on a real BacktestEngine.

NautilusTrader stops a strategy whose start failed, which calls its ``on_stop``. Played
here on the position and the stop the first start left: the strategy starts again in the
middle of a run, fails at a given place, and is stopped. What is asserted is what the
simulated venue holds afterwards, and what an owner who takes over can still do.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("nautilus_trader")

from tests.toolkit._protective_harness import any_venue_measured  # noqa: E402,F401

# What a failed start does on a testnet or live run, not whether this venue may take it.
pytestmark = pytest.mark.usefixtures("any_venue_measured")

from nautilus_trader.model import OrderSide  # noqa: E402

from tests.toolkit.test_protective_checkpoint_cancels_on_engine import (  # noqa: E402
    _resting_entry,
    _run,
    _status,
)
from tests.toolkit.test_protective_checkpoint_on_engine import (  # noqa: E402
    _engine,
    _private,
    _slot_stops,
)
from tests.toolkit.test_protective_closes_on_engine import (  # noqa: E402
    _held,
    _holding,
    _known_before,
    _market,
    _send_on,
)
from tests.toolkit.test_protective_quarantine_on_engine import (  # noqa: E402
    _ENTER_AND_FAIL,
    _THE_CLOSE,
    _bars,
    _later,
    _sent_since,
    _shut_down_flat,
)
from tests.toolkit.test_protective_slots_on_engine import (  # noqa: E402
    _INSTRUMENT,
    _PRICES,
    _config,
    _enter,
)
from tests.toolkit.test_protective_start_gate_on_engine import (  # noqa: E402
    _limit,
    _Logged,
    _start_again,
    _strategy,
)

D = Decimal


def _fail(*_args: object) -> None:
    raise RuntimeError("the start failed")


def _nothing(_s: _Logged) -> None: ...


def _in_the_recovery(s: _Logged) -> None:
    s._protective_stops.recovery._act = _fail


def _after_the_judgement(s: _Logged) -> None:
    s._validate_startup_config = _fail


# Where a start fails: what is made to fail before it, and what its hook does.
_PLACES: dict[str, tuple[Callable[[_Logged], None], Callable[[_Logged], None]]] = {
    "the hook": (_nothing, _fail),
    "the recovery": (_in_the_recovery, _nothing),
    "after the judgement": (_after_the_judgement, _nothing),
}
_BEFORE_THE_JUDGEMENT = {k: v for k, v in _PLACES.items() if k != "after the judgement"}

_SCRIPTS = {"quarantined": _ENTER_AND_FAIL, "not quarantined": {0: _enter("600")}}
_scripts = pytest.mark.parametrize("script", _SCRIPTS.values(), ids=_SCRIPTS)
_places = pytest.mark.parametrize("place", _PLACES.values(), ids=_PLACES)
_unjudged = pytest.mark.parametrize(
    "place", _BEFORE_THE_JUDGEMENT.values(), ids=_BEFORE_THE_JUDGEMENT
)


def _fail_to_start(s: _Logged, place) -> None:
    """The start fails at ``place``; nothing is left broken for a later one."""
    arrange, hook = place
    arrange(s)
    with pytest.raises(RuntimeError, match="the start failed"):
        _start_again(s, hook)
    vars(s._protective_stops.recovery).pop("_act", None)
    vars(s).pop("_validate_startup_config", None)


def _found(s: _Logged, ctx, seen: dict) -> None:
    (seen["stop"],) = _slot_stops(s, ctx)


@_places
@_scripts
def test_a_failed_start_and_the_stop_after_it_leave_the_stop_at_the_venue(
    tmp_path, script, place
) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        _found(s, ctx, seen)
        seen["entry"] = _resting_entry(s) if script is not _ENTER_AND_FAIL else None
        _fail_to_start(s, place)
        s.on_stop()

    strategy = _strategy(tmp_path, script, {2: start_again}, directory=directory)
    engine = _engine(strategy, _bars(5))
    try:
        engine.run()  # and stops the strategy once more at its end
        stop = strategy.cache.order(seen["stop"])
        now = (stop.status.name, stop.trigger_price.as_decimal(), stop.quantity.as_decimal())
        held = _held(strategy)
        entry = _status(strategy, seen["entry"]) if seen["entry"] is not None else "CANCELED"
    finally:
        engine.dispose()
    assert now == ("ACCEPTED", D("90.0"), D("6")) and held == [D("6")]
    assert entry == "CANCELED", "what could add risk goes"


@pytest.mark.parametrize("run", ["live", None, "backtest"])
@pytest.mark.parametrize("where", ["the hook", "after the judgement"])
def test_without_a_directory_the_stop_is_left_too(tmp_path, run, where) -> None:
    """A backtest judges nothing, and its strategy is stopped the same way."""
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        _found(s, ctx, seen)
        _fail_to_start(s, _PLACES[where])
        s.on_stop()

    strategy = _strategy(tmp_path, {0: _enter("600")}, {1: start_again}, run=None)
    if run == "backtest":
        strategy.declare_run_environment(run, use_reduce_only=True)
    elif run is not None:
        strategy.declare_run_environment(run)
    engine = _engine(strategy, _bars(4))
    try:
        engine.run()
        status, held = _status(strategy, seen["stop"]), _held(strategy)
    finally:
        engine.dispose()
    assert (status, held) == ("ACCEPTED", [D("6")])


def test_a_start_that_cannot_open_its_directory_leaves_the_stop_too(tmp_path) -> None:
    """That is where a start fails first, before anything else of it ran."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        _found(s, ctx, seen)
        directory.chmod(0o777)
        with pytest.raises(Exception, match="writable by group or others"):
            s.on_start()
        directory.chmod(0o700)
        s.cancel_order(seen["stop"])
        s.on_stop()

    strategy = _strategy(tmp_path, {0: _enter("600")}, {1: start_again}, directory=directory)
    engine = _engine(strategy, _bars(4))
    try:
        engine.run()
        status, held = _status(strategy, seen["stop"]), _held(strategy)
    finally:
        engine.dispose()
    assert (status, held) == ("ACCEPTED", [D("6")])


def test_a_mode_without_slot_stops_is_stopped_as_before(tmp_path) -> None:
    seen: dict = {}

    def start_again(s: _Logged, _ctx) -> None:
        mode = s._mode
        s._mode = NS(
            uses_strategy_stops=False,
            uses_tick_monitor=False,
            uses_exchange_sl=False,
            uses_native_trailing=False,
            value="none of them",
        )
        with pytest.raises(RuntimeError, match="the start failed"):
            _start_again(s, _fail)
        s._mode = mode
        seen["policy"] = s._shutdown_position_policy

    _run(_engine(_strategy(tmp_path, {}, {1: start_again}), _bars(3)))
    assert seen == {"policy": None}


def test_the_engine_itself_stops_a_strategy_whose_start_failed(tmp_path) -> None:
    """What all of this is for: nobody else comes between the failure and ``on_stop``."""
    stopped: list = []

    class _FailsToStart(_Logged):
        def on_strategy_start(self) -> None:
            _fail()

        def on_strategy_stop(self) -> None:
            stopped.append(self._shutdown_position_policy)

    strategy = _FailsToStart(_config(tmp_path), {}, _PRICES, {})
    strategy.declare_run_environment("live")
    engine = _engine(strategy, _bars(3))
    try:
        with pytest.raises(RuntimeError, match="the start failed"):
            engine.run()
    finally:
        engine.dispose()
    assert stopped and set(stopped) == {"preserve"}


# What a strategy might still ask for once its start failed.
_ASKED: dict[str, Callable[[_Logged, dict], object]] = {
    "cancel of the stop": lambda s, o: s.cancel_order(o["stop"]),
    "cancel of several": lambda s, o: s.cancel_orders([o["stop"]]),
    "cancel of all": lambda s, _o: s.cancel_all_orders(_INSTRUMENT.id),
    "an entry": lambda s, _o: s.submit_order(_market(s, OrderSide.BUY, "4")),
    "an exit of its own": lambda s, _o: s.submit_order(_market(s, OrderSide.SELL, "6")),
    "a looser stop": lambda s, o: s.modify_order(
        o["stop"], trigger_price=_INSTRUMENT.make_price(D("70"))
    ),
}


@pytest.mark.parametrize("ask", _ASKED.values(), ids=_ASKED)
@_unjudged
def test_what_was_never_judged_stays_as_it_is_after_the_failure(tmp_path, place, ask) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        _found(s, ctx, seen)
        _fail_to_start(s, place)
        _known_before(s, seen)
        seen["answer"] = ask(s, seen)
        _later(s, 1000, "look", lambda: look(s))

    def look(s: _Logged) -> None:
        stop = s.cache.order(seen["stop"])
        seen["now"] = (stop.status.name, stop.trigger_price.as_decimal())
        seen["held"], seen["sent"] = _held(s), _sent_since(s, seen)

    strategy = _strategy(tmp_path, {0: _enter("600")}, {1: start_again}, directory=directory)
    _run(_engine(strategy, _bars(4)))
    assert seen["now"] == ("ACCEPTED", D("90.0"))
    assert (seen["held"], seen["sent"]) == ([D("6")], [])
    assert seen["answer"] in (None, False)


@pytest.mark.parametrize("run", ["testnet", "backtest"])
def test_with_nothing_left_to_judge_nothing_is_held_back_after_the_failure(tmp_path, run) -> None:
    """The start had judged everything as recorded before it failed, or is a backtest's,
    which judges nothing."""
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        _found(s, ctx, seen)
        _fail_to_start(s, _PLACES["the hook" if run == "backtest" else "after the judgement"])
        order = _limit(s)
        seen["answer"], seen["entry"] = s.submit_order(order), order.client_order_id
        s.cancel_order(seen["stop"])
        _later(s, 1000, "look", lambda: look(s))

    def look(s: _Logged) -> None:
        seen["now"] = [_status(s, seen[name]) for name in ("entry", "stop")]

    directory = _private(tmp_path.resolve() / "checkpoint") if run == "testnet" else None
    strategy = _strategy(tmp_path, {0: _enter("600")}, {1: start_again}, run=None, directory=None)
    if directory is None:
        strategy.declare_run_environment(run, use_reduce_only=True)
    else:
        strategy.declare_run_environment(run)
        strategy.declare_checkpoint_directory(directory)
    _run(_engine(strategy, _bars(4)))
    assert (seen["answer"], seen["now"]) == (None, ["ACCEPTED", "CANCELED"])


def test_a_flattens_close_in_a_list_gets_no_leave_after_the_failure(tmp_path) -> None:
    """It goes out by itself, as everywhere."""
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        _found(s, ctx, seen)
        _fail_to_start(s, _PLACES["the hook"])
        s.order_tracker_for(_INSTRUMENT.id).record_reduce_only_refusal()
        s.prepare_shutdown("flatten")
        held = _holding(s)
        s.close_all_positions_with_fallback(_INSTRUMENT.id)
        del s.submit_order
        seen["answer"] = s.submit_order_list(held)
        _later(s, 1000, "look", lambda: seen.update(held=_held(s)))

    _run(_engine(_strategy(tmp_path, {0: _enter("600")}, {1: start_again}), _bars(4)))
    assert (seen["answer"], seen["held"]) == (False, [D("6")])


def test_a_close_nobody_declared_gets_no_leave_after_the_failure(tmp_path) -> None:
    """The plain form of a runner's containment is an order like any other then."""
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        _found(s, ctx, seen)
        _fail_to_start(s, _PLACES["the hook"])
        _known_before(s, seen)
        tracker = s.order_tracker_for(_INSTRUMENT.id)
        tracker.record_reduce_only_refusal()
        s.close_all_positions_with_fallback(_INSTRUMENT.id)
        seen["spent"] = tracker.plain_close_submitted
        _later(s, 1000, "look", lambda: seen.update(sent=_sent_since(s, seen), held=_held(s)))

    _run(_engine(_strategy(tmp_path, {0: _enter("600")}, {1: start_again}), _bars(4)))
    assert (seen["sent"], seen["held"], seen["spent"]) == ([], [D("6")], False)


# ---- who takes over -------------------------------------------------------------------------


@pytest.mark.parametrize("plain", [False, True], ids=["reduce-only", "plain"])
@pytest.mark.parametrize("stopped", [False, True], ids=["not stopped yet", "stopped"])
@_places
@_scripts
def test_a_flatten_declared_after_the_failure_cancels_and_closes(
    tmp_path, script, place, stopped, plain
) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        _found(s, ctx, seen)
        _fail_to_start(s, place)
        if stopped:
            s.on_stop()
        if plain:
            s.order_tracker_for(_INSTRUMENT.id).record_reduce_only_refusal()
        _shut_down_flat(s, seen)

    strategy = _strategy(tmp_path, script, {2: start_again}, directory=directory)
    engine = _engine(strategy, _bars(5))
    try:
        engine.run()
        sent, held = _sent_since(strategy, seen), _held(strategy)
        left = [o.client_order_id for o in strategy.cache.orders_open()]
    finally:
        engine.dispose()
    assert seen["calls"] == [seen["stop"], "close", "flat"]
    assert (sent, held, left) == (_THE_CLOSE, [], [])


@pytest.mark.parametrize("form", ["reduce-only", "plain", "plain, sent on later"])
@_places
@_scripts
def test_an_emergency_close_after_the_failure_cancels_and_closes(
    tmp_path, script, place, form
) -> None:
    """The close may reach the strategy's own call only after the emergency close returned."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        _found(s, ctx, seen)
        _fail_to_start(s, place)
        s.on_stop()
        _known_before(s, seen)
        if form != "reduce-only":
            s.order_tracker_for(_INSTRUMENT.id).record_reduce_only_refusal()
        if form != "plain, sent on later":
            s.emergency_close()
            return
        held = _holding(s)
        s.emergency_close()
        _later(s, 1, "sent-on", lambda: seen.update(answers=_send_on(s, held)))

    strategy = _strategy(tmp_path, script, {2: start_again}, directory=directory)
    engine = _engine(strategy, _bars(5))
    try:
        engine.run()
        sent, held = _sent_since(strategy, seen), _held(strategy)
        left = [o.client_order_id for o in strategy.cache.orders_open()]
    finally:
        engine.dispose()
    assert (sent, held, left) == (_THE_CLOSE, [], [])


def test_a_flatten_given_up_after_the_failure_ends_its_leave(tmp_path) -> None:
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        _found(s, ctx, seen)
        _fail_to_start(s, _PLACES["the hook"])
        s.prepare_shutdown("flatten")
        s.shutdown_incomplete()
        s.cancel_all_orders(_INSTRUMENT.id)
        s.cancel_order(seen["stop"])
        _later(s, 1000, "look", lambda: seen.update(status=_status(s, seen["stop"])))

    _run(_engine(_strategy(tmp_path, {0: _enter("600")}, {1: start_again}), _bars(4)))
    assert seen["status"] == "ACCEPTED"


def test_a_flatten_declared_before_the_failure_is_what_the_stop_goes_by(tmp_path) -> None:
    seen: dict = {}

    def hook(s: _Logged) -> None:
        s.prepare_shutdown("flatten")
        _fail()

    def start_again(s: _Logged, ctx) -> None:
        _found(s, ctx, seen)
        _fail_to_start(s, (_nothing, hook))
        s.on_stop()
        _later(s, 1000, "look", lambda: seen.update(status=_status(s, seen["stop"])))

    _run(_engine(_strategy(tmp_path, {0: _enter("600")}, {1: start_again}), _bars(4)))
    assert seen["status"] == "CANCELED"


# ---- and the start after it --------------------------------------------------------------------


@_places
def test_the_next_start_is_like_any_other(tmp_path, place) -> None:
    """It finds everything as recorded and takes it back; the strategy decides again, is
    not paused, and its orders and cancels go out."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {"decided": 0}

    def start_again(s: _Logged, ctx) -> None:
        _found(s, ctx, seen)
        _fail_to_start(s, place)
        _start_again(s, _nothing)
        # A recovery that failed half way has quarantined the position, for good.
        seen["quarantined"] = bool(s.block_reasons)
        order = _limit(s)
        seen["answer"] = s.submit_order(order)
        s._script = dict.fromkeys(range(20), lambda *_a: seen.update(decided=seen["decided"] + 1))
        if seen["answer"] is not False:
            _later(s, 1000, "look", lambda: seen.update(status=_status(s, order.client_order_id)))
        _later(s, 3 * 3_600_000, "gone", lambda: s.cancel_order(seen["stop"]))
        _later(
            s, 3 * 3_600_000 + 1, "look-again", lambda: seen.update(stop=_status(s, seen["stop"]))
        )

    strategy = _strategy(tmp_path, {0: _enter("600")}, {1: start_again}, directory=directory)
    _run(_engine(strategy, _bars(7)))
    assert seen["quarantined"] == (place is _PLACES["the recovery"])
    if seen["quarantined"]:
        assert (seen["answer"], seen["stop"]) == (False, "ACCEPTED")
        return
    assert (seen["answer"], seen["status"]) == (None, "ACCEPTED")
    assert seen["decided"] > 0 and seen["stop"] == "CANCELED"


def test_a_reset_after_the_failure_lifts_the_gate(tmp_path) -> None:
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        _found(s, ctx, seen)
        _fail_to_start(s, _PLACES["the hook"])
        s.on_reset()
        order = _limit(s)
        seen["answer"], seen["policy"] = s.submit_order(order), s._shutdown_position_policy
        s.cancel_order(seen["stop"])
        _later(
            s,
            1000,
            "look",
            lambda: seen.update(
                statuses=[_status(s, order.client_order_id), _status(s, seen["stop"])]
            ),
        )

    _run(_engine(_strategy(tmp_path, {0: _enter("600")}, {1: start_again}), _bars(4)))
    assert (seen["answer"], seen["policy"]) == (None, None)
    assert seen["statuses"] == ["ACCEPTED", "CANCELED"]
