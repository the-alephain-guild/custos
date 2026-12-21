"""An exit signal's close that a runner's order gate sends on late, on a real BacktestEngine.

Once the venue has refused the reduce-only form, an exit goes out as an order like any
other. The gate takes it and sends it on later, played here by a ``submit_order`` that
holds what it is given; the position may be smaller by then, or gone. What is asserted is
what the simulated venue holds afterwards.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

pytest.importorskip("nautilus_trader")

from nautilus_trader.model import OrderSide  # noqa: E402

from tests.toolkit.test_protective_checkpoint_cancels_on_engine import _run  # noqa: E402
from tests.toolkit.test_protective_checkpoint_on_engine import (  # noqa: E402
    _engine,
    _private,
    _slot_stops,
)
from tests.toolkit.test_protective_closes_on_engine import (  # noqa: E402
    _THROUGH_THE_STOP,
    _held,
    _holding,
    _known_before,
    _Reduces,
    _send_on,
)
from tests.toolkit.test_protective_quarantine_on_engine import (  # noqa: E402
    _bars,
    _later,
    _quarantine_now,
    _sent_since,
    _Watched,
    _watched,
)
from tests.toolkit.test_protective_slots_on_engine import (  # noqa: E402
    _PRICES,
    _config,
    _enter,
    _exit,
)

D = Decimal
# The whole position of six, and a scale-out of two units at 100.
_ALL, _PART = None, "200"
_sizes = pytest.mark.parametrize("amount", [_ALL, _PART], ids=["all of it", "a part"])


def _signed(s: _Watched) -> list:
    return [p.signed_qty for p in s.cache.positions_open()]


@_sizes
def test_an_exit_sent_on_after_the_stop_closed_the_position_opens_nothing(tmp_path, amount) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def hold(s: _Watched, ctx) -> None:
        (seen["stop"],) = _slot_stops(s, ctx)
        ctx.order_tracker.record_reduce_only_refusal()
        seen["asked"] = _holding(s)

    def late(s: _Watched, _ctx) -> None:
        seen["the stop"] = s.cache.order(seen["stop"]).status.name
        seen["forms"] = [(o.side, o.is_reduce_only) for o in seen["asked"]]
        seen["held"], seen["answers"] = _held(s), _send_on(s, seen["asked"])

    script = {0: _enter("600"), 2: _exit(amount)}
    strategy = _watched(tmp_path, directory, script, {2: hold, 4: late})
    engine = _engine(strategy, [*_bars(4), _THROUGH_THE_STOP, *[("85",) * 4] * 2])
    try:
        engine.run()
        after = _signed(strategy)
    finally:
        engine.dispose()
    assert (seen["the stop"], seen["held"]) == ("FILLED", [])
    assert seen["forms"] == [(OrderSide.SELL, False)]
    assert (seen["answers"], after) == ([False], [])


# What of the six is taken off elsewhere while the gate has the exit, and what then comes of
# it: the exit goes as far as it can only close.
_LATE = {
    "all, nothing taken off": (_ALL, None, None, []),
    "all, some taken off": (_ALL, "1", False, [D("5")]),
    "a part, nothing taken off": (_PART, None, None, [D("4")]),
    "a part, as much is left": (_PART, "4", None, []),
    "a part, less is left": (_PART, "5", False, [D("1")]),
}


@pytest.mark.parametrize(("amount", "taken", "answer", "left"), _LATE.values(), ids=_LATE)
def test_an_exit_sent_on_late_goes_as_long_as_it_only_closes(
    tmp_path, amount, taken, answer, left
) -> None:
    """A refused one gives its one attempt back and holds up no later exit."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def hold(s: _Watched, ctx) -> None:
        ctx.order_tracker.record_reduce_only_refusal()
        seen["asked"] = _holding(s)

    def take_off(s: _Watched, _ctx) -> None:
        if taken is not None:
            s._venue_reduce(taken)
        _later(s, 1, "sent-on", lambda: send(s, _ctx))

    def send(s: _Watched, ctx) -> None:
        seen["spent"] = ctx.order_tracker.plain_close_submitted
        seen["answers"] = _send_on(s, seen["asked"])
        seen["after"] = (
            ctx.order_tracker.plain_close_submitted,
            ctx.order_tracker.close_order_ids,
        )
        _later(s, 1, "look", lambda: seen.update(held=_held(s)))

    script = {0: _enter("600"), 2: _exit(amount)}
    strategy = _Reduces(_config(tmp_path), script, _PRICES, {2: hold, 3: take_off})
    strategy.declare_run_environment("testnet")
    strategy.declare_checkpoint_directory(directory)
    _run(_engine(strategy, _bars(6)))
    assert seen["spent"] and seen["answers"] == [answer]
    assert seen["held"] == left
    if answer is False:
        assert seen["after"] == (False, [])


@_sizes
def test_an_exit_decided_before_a_quarantine_gets_no_leave_in_it(tmp_path, amount) -> None:
    """It is the strategy's decision, not the close of a runner or an operator."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def hold(s: _Watched, ctx) -> None:
        ctx.order_tracker.record_reduce_only_refusal()
        seen["asked"] = _holding(s)

    def quarantined(s: _Watched, ctx) -> None:
        _quarantine_now(s, ctx)
        seen["answers"] = _send_on(s, seen["asked"])
        _later(s, 1, "look", lambda: seen.update(held=_held(s)))

    script = {0: _enter("600"), 2: _exit(amount)}
    strategy = _watched(tmp_path, directory, script, {2: hold, 3: quarantined})
    _run(_engine(strategy, _bars(5)))
    assert (seen["answers"], seen["held"]) == ([False], [D("6")])


@_sizes
@pytest.mark.parametrize("plain", [False, True], ids=["reduce-only", "plain"])
def test_an_exit_that_is_not_late_goes_out_as_before(tmp_path, amount, plain) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def before(s: _Watched, ctx) -> None:
        if plain:
            ctx.order_tracker.record_reduce_only_refusal()
        _known_before(s, seen)

    script = {0: _enter("600"), 2: _exit(amount)}
    strategy = _watched(tmp_path, directory, script, {2: before})
    engine = _engine(strategy, _bars(5))
    try:
        engine.run()
        sent = [entry for entry in _sent_since(strategy, seen) if entry[0] == "MARKET"]
        held = _held(strategy)
    finally:
        engine.dispose()
    assert sent == [("MARKET", "SELL", "FILLED")]
    assert held == ([] if amount is None else [D("4")])
