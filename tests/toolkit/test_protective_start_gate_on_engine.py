"""What a strategy's own start may send before the slot stops found are judged, on a real
BacktestEngine.

The strategy starts a second time in the middle of a run, through its own ``on_start``,
on the position and the orders the first start left at the venue: what a process started
again finds after its reconciliation. What it does in ``on_strategy_start`` then runs
before anything was judged. What is asserted is what the simulated venue holds and what
reached NautilusTrader's own calls.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("nautilus_trader")

from tests.toolkit._protective_harness import any_venue_measured  # noqa: E402,F401

# What a start holds back on a testnet or live run, not whether this venue may take it.
pytestmark = pytest.mark.usefixtures("any_venue_measured")

from custos_toolkit_nautilus.adapter.strategy_core import BlockReason  # noqa: E402
from nautilus_trader.model import OrderSide  # noqa: E402

from tests.toolkit.test_protective_checkpoint_cancels_on_engine import (  # noqa: E402
    _reentering,
    _resting_entry,
    _run,
    _status,
)
from tests.toolkit.test_protective_checkpoint_on_engine import (  # noqa: E402
    _engine,
    _private,
    _slot_stops,
    _venue_cancels,
)
from tests.toolkit.test_protective_quarantine_on_engine import (  # noqa: E402
    _ENTER_AND_FAIL,
    _KEY,
    _bars,
    _section,
    _Watched,
)
from tests.toolkit.test_protective_slots_on_engine import (  # noqa: E402
    _INSTRUMENT,
    _PRICES,
    _config,
    _enter,
)

D = Decimal


class _Logged(_Watched):
    """The watched strategy, and what it logs."""

    said: list[str]

    @property
    def log(self):
        if not hasattr(self, "said"):
            self.said = []

        def note(message: str, **_how: object) -> None:
            self.said.append(message)

        return NS(debug=note, info=note, warning=note, error=note)


def _strategy(
    tmp_path: Path,
    script,
    after,
    *,
    run: str | None = "testnet",
    directory: Path | None = None,
) -> _Logged:
    strategy = _Logged(_config(tmp_path), script, _PRICES, after)
    if run is not None:
        strategy.declare_run_environment(run)
    if directory is not None:
        strategy.declare_checkpoint_directory(directory)
        strategy.declare_reconciliation_confirmed("binance_perpetual")
    return strategy


def _start_again(s: _Logged, hook: Callable[[_Logged], None]) -> None:
    """The strategy's own start, with ``hook`` as what it does there for itself."""
    s.on_strategy_start = lambda: hook(s)
    s.on_start()


def _limit(s: _Logged, price: str = "50"):
    return s.order_factory.limit(
        instrument_id=_INSTRUMENT.id,
        order_side=OrderSide.BUY,
        quantity=_INSTRUMENT.make_qty(1),
        price=_INSTRUMENT.make_price(D(price)),
    )


def _buy(s: _Logged):
    return s.order_factory.market(
        instrument_id=_INSTRUMENT.id,
        order_side=OrderSide.BUY,
        quantity=_INSTRUMENT.make_qty(4),
    )


# What a start hook asks for, by name. Each says what it was answered.
_ASKED: dict[str, Callable[[_Logged, dict], object]] = {
    "cancel of the stop": lambda s, o: s.cancel_order(o["stop"]),
    "cancel of several": lambda s, o: s.cancel_orders([o["stop"]]),
    "cancel of all": lambda s, _o: s.cancel_all_orders(_INSTRUMENT.id),
    "an entry": lambda s, _o: s.submit_order(_buy(s)),
    "a resting entry": lambda s, _o: s.submit_order(_limit(s)),
    "a list": lambda s, _o: s.submit_order_list([_limit(s), _limit(s, "51")]),
    "a looser stop": lambda s, o: s.modify_order(
        o["stop"], trigger_price=_INSTRUMENT.make_price(D("70"))
    ),
    "looser stops": lambda s, o: s.modify_orders(
        [(o["stop"], None, None, _INSTRUMENT.make_price(D("70")))]
    ),
}

# How the run was declared, and whether its file has the instrument quarantined.
_RUNS = {
    "quarantined on file": ("testnet", True, _ENTER_AND_FAIL),
    "as recorded": ("testnet", True, {0: _enter("600")}),
    "no directory": ("live", False, {0: _enter("600")}),
    "nothing declared": (None, False, {0: _enter("600")}),
}


@pytest.mark.parametrize("ask", _ASKED.values(), ids=_ASKED)
@pytest.mark.parametrize(("run", "files", "script"), _RUNS.values(), ids=_RUNS)
def test_a_start_hook_changes_nothing_at_the_venue(tmp_path, run, files, script, ask) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint") if files else None
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        (seen["stop"],) = _slot_stops(s, ctx)
        seen["before"] = {o.client_order_id for o in s.cache.orders()}

        def hook(s: _Logged) -> None:
            s.said.clear()
            seen["answer"] = ask(s, seen)
            seen["said"] = list(s.said)

        _start_again(s, hook)

    def look(s: _Logged, _ctx) -> None:
        stop = s.cache.order(seen["stop"])
        seen["the stop"] = (stop.status.name, stop.trigger_price.as_decimal())
        seen["held"] = [p.quantity.as_decimal() for p in s.cache.positions_open()]
        seen["new"] = {o.client_order_id for o in s.cache.orders()} - seen["before"]

    strategy = _strategy(tmp_path, script, {2: start_again, 3: look}, run=run, directory=directory)
    _run(_engine(strategy, _bars(5)))
    assert seen["the stop"] == ("ACCEPTED", D("90.0"))
    assert seen["held"] == [D("6")]
    assert seen["new"] == set(), "neither the hook's order nor a guard for a stop taken down"
    assert seen["answer"] in (None, False)
    assert any("before the slot stops found are judged" in line for line in seen["said"])


@pytest.mark.parametrize("ask", ["an entry", "a resting entry", "a list"])
def test_an_order_refused_during_the_start_is_answered_as_refused(tmp_path, ask) -> None:
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        (seen["stop"],) = _slot_stops(s, ctx)
        _start_again(s, lambda s: seen.update(answer=_ASKED[ask](s, seen)))

    strategy = _strategy(tmp_path, {0: _enter("600")}, {1: start_again})
    _run(_engine(strategy, _bars(4)))
    assert seen["answer"] is False


@pytest.mark.parametrize("how", ["one", "several", "all"])
def test_a_start_hook_may_still_cancel_an_entry_left_resting(tmp_path, how) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def enter_and_rest(s, ctx, bar):
        seen["entry"] = _resting_entry(s)
        return _enter("600")(s, ctx, bar)

    def start_again(s: _Logged, ctx) -> None:
        (seen["stop"],) = _slot_stops(s, ctx)

        def hook(s: _Logged) -> None:
            if how == "one":
                s.cancel_order(seen["entry"])
            elif how == "several":
                s.cancel_orders([seen["entry"], seen["stop"]])
            else:
                s.cancel_all_orders(_INSTRUMENT.id)

        _start_again(s, hook)

    def look(s: _Logged, _ctx) -> None:
        seen["status"] = (_status(s, seen["entry"]), _status(s, seen["stop"]))
        seen["reasons"] = s.block_reasons

    strategy = _strategy(
        tmp_path, {0: enter_and_rest}, {1: start_again, 2: look}, directory=directory
    )
    _run(_engine(strategy, _bars(4)))
    assert seen["status"] == ("CANCELED", "ACCEPTED")
    assert seen["reasons"] == frozenset(), "everything is as recorded, and taken back"


def test_an_emergency_close_in_a_start_hook_takes_no_stop_down(tmp_path) -> None:
    """The closing order it builds is refused like any other order, and not taken for one
    that was sent; so are its cancels, or the position would be left with neither."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        (seen["stop"],) = _slot_stops(s, ctx)

        def hook(s: _Logged) -> None:
            tracker = s.order_tracker_for(_INSTRUMENT.id)
            tracker.record_reduce_only_refusal()
            s.emergency_close()
            seen["spent"] = (tracker.plain_close_submitted, tracker.close_order_ids)

        _start_again(s, hook)

    def look(s: _Logged, _ctx) -> None:
        seen["status"] = _status(s, seen["stop"])
        seen["held"] = [p.quantity.as_decimal() for p in s.cache.positions_open()]

    strategy = _strategy(tmp_path, _ENTER_AND_FAIL, {2: start_again, 3: look}, directory=directory)
    _run(_engine(strategy, _bars(5)))
    assert (seen["status"], seen["held"]) == ("ACCEPTED", [D("6")])
    assert seen["spent"] == (False, []), "the close is not taken for one that was sent"


def test_the_recoverys_own_guard_goes_out_while_the_hooks_order_does_not(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        (stop,) = _slot_stops(s, ctx)
        s._venue_cancel_order(stop, None, None)  # by hand, at the venue
        _start_again(s, lambda s: seen.update(answer=s.submit_order(_limit(s))))
        (ctx,) = s._contexts.values()
        seen["guards"] = [s.cache.order(o) for o in ctx.protective_slots.guard_ids()]

    strategy = _strategy(tmp_path, _ENTER_AND_FAIL, {2: start_again}, directory=directory)
    _run(_engine(strategy, _bars(4)))
    (guard,) = seen["guards"]
    assert seen["answer"] is False
    assert guard is not None and guard.quantity.as_decimal() == D("6")


def test_the_recovery_goes_on_with_a_cancel_and_covers_what_it_leaves(tmp_path) -> None:
    """A stop its slot had let go of when the process ended is cancelled by the start, and
    the slot gets another one, while the strategy's own calls are refused: those of its hook,
    and those it makes when it is called back from inside the recovery."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        (seen["let go"],) = _slot_stops(s, ctx)
        with s._checkpoint.event():
            ctx.protective_slots.retire_order(seen["let go"])

        def called_back() -> None:
            seen["called back"] = s.submit_order(_limit(s))

        _reentering(s, seen["let go"], called_back)
        _start_again(s, lambda s: seen.update(answer=s.submit_order(_limit(s))))

    def look(s: _Logged, ctx) -> None:
        seen["status"] = _status(s, seen["let go"])
        seen["stops"] = [s.cache.order(o).quantity.as_decimal() for o in _slot_stops(s, ctx)]
        seen["reasons"] = s.block_reasons

    strategy = _strategy(
        tmp_path, {0: _enter("600")}, {1: start_again, 2: look}, directory=directory
    )
    _run(_engine(strategy, _bars(4)))
    assert (seen["answer"], seen["called back"]) == (False, False)
    assert (seen["status"], seen["stops"]) == ("CANCELED", [D("6")])
    assert seen["reasons"] == frozenset()


def test_after_a_start_that_took_everything_back_orders_go_out_again(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def start_again(s: _Logged, _ctx) -> None:
        _start_again(s, lambda _s: None)
        order = _limit(s)
        seen["answer"] = s.submit_order(order)
        seen["order"] = order.client_order_id

    def look(s: _Logged, ctx) -> None:
        seen["status"] = _status(s, seen["order"])
        assert _slot_stops(s, ctx)
        reached = _venue_cancels(s)
        s.cancel_all_orders(_INSTRUMENT.id)
        seen["reached"] = list(reached)

    strategy = _strategy(
        tmp_path, {0: _enter("600")}, {1: start_again, 2: look}, directory=directory
    )
    _run(_engine(strategy, _bars(4)))
    assert (seen["answer"], seen["status"]) == (None, "ACCEPTED")
    assert seen["reached"] == [_INSTRUMENT.id]


@pytest.mark.parametrize("where", ["the hook", "the recovery"])
def test_a_start_that_fails_before_it_judged_keeps_the_gate(tmp_path, where) -> None:
    """Nothing says what the stop is, and the first to act after the failure is the
    strategy's own ``on_stop``."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def start_again(s: _Logged, ctx) -> None:
        (seen["stop"],) = _slot_stops(s, ctx)

        def fail(*_args) -> None:
            raise RuntimeError("the start failed")

        if where == "the recovery":
            s._reconciler.recover_from_existing_positions = fail
        with pytest.raises(RuntimeError, match="the start failed"):
            _start_again(s, fail if where == "the hook" else lambda _s: None)
        s.said.clear()
        s.cancel_order(seen["stop"])
        seen["status"], seen["said"] = _status(s, seen["stop"]), list(s.said)

    strategy = _strategy(tmp_path, {0: _enter("600")}, {1: start_again}, directory=directory)
    _run(_engine(strategy, _bars(3)))
    assert seen["status"] == "ACCEPTED"
    (line,) = seen["said"]
    assert "its start failed" in line and "before the slot stops found are judged" in line


@pytest.mark.parametrize("run", ["backtest", "sandbox"])
def test_a_backtest_or_sandbox_start_is_as_free_as_before(tmp_path, run) -> None:
    """Neither keeps a position across a restart, so there is nothing to judge."""
    seen: dict = {}

    class _Trades(_Logged):
        def on_strategy_start(self) -> None:
            order = _limit(self)
            seen["answer"] = self.submit_order(order)
            seen["order"] = order.client_order_id

    strategy = _Trades(_config(tmp_path), {}, _PRICES, {})
    if run == "backtest":
        strategy.declare_run_environment(run, use_reduce_only=True)
    else:
        strategy.declare_run_environment(run)
    strategy._after = {1: lambda s, _ctx: seen.update(status=_status(s, seen["order"]))}
    _run(_engine(strategy, _bars(4)))
    assert (seen["answer"], seen["status"]) == (None, "ACCEPTED")


def test_a_mode_without_slot_stops_starts_as_before(tmp_path) -> None:
    """Its stops are nothing the start judges."""
    seen: dict = {}

    def start_again(s: _Logged, _ctx) -> None:
        mode, s._mode = (
            s._mode,
            NS(
                uses_strategy_stops=False,
                uses_tick_monitor=False,
                uses_exchange_sl=False,
                uses_native_trailing=False,
                value="none of them",
            ),
        )
        _start_again(s, lambda s: seen.update(answer=s.submit_order(_limit(s))))
        s._mode = mode

    strategy = _strategy(tmp_path, {}, {1: start_again})
    _run(_engine(strategy, _bars(3)))
    assert seen == {"answer": None}


def test_what_a_second_start_found_is_still_what_the_file_says(tmp_path) -> None:
    """The gate holds for a quarantine the file has: its stop, its reason, its pause."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def start_again(s: _Logged, _ctx) -> None:
        before = _section(directory, s)
        _start_again(s, lambda s: s.cancel_all_orders(_INSTRUMENT.id))
        after = _section(directory, s)
        seen["same"] = (after.orders, after.quarantine_reason) == (
            before.orders,
            before.quarantine_reason,
        )
        seen["reasons"] = s.block_reasons

    strategy = _strategy(tmp_path, _ENTER_AND_FAIL, {2: start_again}, directory=directory)
    _run(_engine(strategy, _bars(4)))
    assert seen["same"]
    assert (BlockReason.QUARANTINED, _KEY) in seen["reasons"]
