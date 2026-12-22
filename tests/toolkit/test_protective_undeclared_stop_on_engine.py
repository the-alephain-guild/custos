"""A strategy stopped without a word on what becomes of its position, on a real
BacktestEngine.

Whoever runs the strategy declares that with ``prepare_shutdown`` before it asks the engine
to stop. A run can end without it: it failed, it was cancelled, something in the process
asked the engine to shut down. The engine calls ``on_stop`` all the same. What is asserted is
what the simulated venue holds afterwards.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

pytest.importorskip("nautilus_trader")

from tests.toolkit._protective_harness import any_venue_measured  # noqa: E402,F401

# What a stop keeps on a testnet or live run, not whether this venue may take it.
pytestmark = pytest.mark.usefixtures("any_venue_measured")

from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode  # noqa: E402
from nautilus_trader.execution import StaticLatencyModel  # noqa: E402
from nautilus_trader.model import OrderSide  # noqa: E402

from tests.toolkit.test_protective_checkpoint_cancels_on_engine import (  # noqa: E402
    _resting_entry,
    _status,
)
from tests.toolkit.test_protective_checkpoint_on_engine import (  # noqa: E402
    _engine,
    _private,
    _slot_stops,
    _venue_cancels,
)
from tests.toolkit.test_protective_closes_on_engine import (  # noqa: E402
    _flatten_and_cancel,
    _held,
)
from tests.toolkit.test_protective_quarantine_on_engine import _bars, _later  # noqa: E402
from tests.toolkit.test_protective_slots_on_engine import (  # noqa: E402
    _INSTRUMENT,
    _PRICES,
    _config,
    _enter,
    _Scripted,
)
from tests.toolkit.test_protective_start_gate_on_engine import (  # noqa: E402
    _Logged,
    _start_again,
    _strategy,
)

D = Decimal
_ENTER = {0: _enter("600")}


def _after_the_end(tmp_path, before_the_end, **options) -> tuple[str, str, list]:
    """Entered with a stop and a resting entry, then stopped by the engine at the end of its
    data. Says what became of both and what is held."""
    seen: dict = {}

    def look(s: _Logged, ctx) -> None:
        (seen["stop"],) = _slot_stops(s, ctx)
        seen["entry"] = _resting_entry(s)
        before_the_end(s)

    strategy = _strategy(tmp_path, _ENTER, {1: look}, **options)
    engine = _engine(strategy, _bars(3))
    try:
        engine.run()
        return _status(strategy, seen["stop"]), _status(strategy, seen["entry"]), _held(strategy)
    finally:
        engine.dispose()


def _nothing(_s: _Logged) -> None: ...


@pytest.mark.parametrize(
    ("run", "files"),
    [("testnet", True), ("live", True), ("testnet", False), ("live", False), (None, False)],
)
def test_a_stop_nobody_declared_anything_for_keeps_the_protection(tmp_path, run, files) -> None:
    """The entry goes: it could fill once nothing runs that would guard it."""
    directory = _private(tmp_path.resolve() / "checkpoint") if files else None
    left = _after_the_end(tmp_path, _nothing, run=run, directory=directory)
    assert left == ("ACCEPTED", "CANCELED", [D("6")])


@pytest.mark.parametrize("declared", [None, "preserve"])
def test_an_entry_the_venue_has_not_answered_yet_is_cancelled_too(tmp_path, declared) -> None:
    """It could be accepted and fill once nothing runs that would guard it. What only
    reduces is left on its way, answered or not. The venue takes a second to answer."""
    on_the_way: dict = {}
    seen: dict = {}

    def sends(s: _Logged, _ctx) -> None:
        on_the_way[_resting_entry(s)] = "entry"
        target = s.order_factory.limit(
            instrument_id=_INSTRUMENT.id,
            order_side=OrderSide.SELL,
            quantity=_INSTRUMENT.make_qty(1),
            price=_INSTRUMENT.make_price(D("150")),
            reduce_only=True,
        )
        s.submit_order(target)
        on_the_way[target.client_order_id] = "target"
        if declared is not None:
            s.prepare_shutdown(declared)

    strategy = _strategy(tmp_path, _ENTER, {2: sends})  # on the last bar there is
    engine = _engine(strategy, _bars(3), latency=StaticLatencyModel(base_latency_nanos=10**9))
    cleaned_up = strategy.on_stop

    def stops() -> None:
        seen["statuses"] = {_status(strategy, order_id) for order_id in on_the_way}
        reached = _venue_cancels(strategy)
        cleaned_up()
        seen["cancelled"] = [on_the_way.get(order_id, order_id) for order_id in reached]

    strategy.on_stop = stops
    try:
        engine.run()
        assert _held(strategy) == [D("6")]
    finally:
        engine.dispose()
    assert seen == {"statuses": {"SUBMITTED"}, "cancelled": ["entry"]}


def test_what_an_order_is_cancelled_for_is_asked_once(tmp_path) -> None:
    """A change of a resting entry that the venue has not answered leaves it both open and on
    its way."""
    strategy = _strategy(tmp_path, _ENTER, {1: lambda s, _ctx: _resting_entry(s)})
    engine = _engine(strategy, _bars(3), latency=StaticLatencyModel(base_latency_nanos=10**9))
    seen: dict = {}
    cleaned_up = strategy.on_stop

    def changes_and_stops() -> None:
        (entry,) = [o for o in strategy.cache.orders_open() if not o.is_reduce_only]
        strategy.modify_order(entry.client_order_id, price=_INSTRUMENT.make_price(D("51")))
        assert _status(strategy, entry.client_order_id) == "PENDING_UPDATE"
        reached = _venue_cancels(strategy)
        cleaned_up()
        seen["reached"] = [order_id == entry.client_order_id for order_id in reached]

    strategy.on_stop = changes_and_stops
    try:
        engine.run()
    finally:
        engine.dispose()
    assert seen["reached"] == [True]


def test_a_declared_flatten_still_cancels_every_order(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    left = _after_the_end(tmp_path, lambda s: s.prepare_shutdown("flatten"), directory=directory)
    assert left == ("CANCELED", "CANCELED", [D("6")])


def test_the_stop_after_a_flatten_given_up_keeps_what_was_placed_again(tmp_path) -> None:
    """Nothing is declared after that, and the flatten is over."""
    directory = _private(tmp_path.resolve() / "checkpoint")

    def give_up(s: _Logged, _ctx) -> None:
        _flatten_and_cancel(s)
        _later(s, 1000, "gives-up", s.shutdown_incomplete)

    strategy = _strategy(tmp_path, _ENTER, {1: give_up}, directory=directory)
    engine = _engine(strategy, _bars(4))
    try:
        engine.run()
        resting = [o.trigger_price.as_decimal() for o in strategy.cache.orders_open()]
        left = resting, _held(strategy)
    finally:
        engine.dispose()
    assert left == ([D("90.0")], [D("6")])


@pytest.mark.parametrize("run", ["backtest", "sandbox"])
def test_a_run_that_keeps_no_position_is_stopped_as_before(tmp_path, run) -> None:
    strategy = _strategy(tmp_path, _ENTER, {}, run=None)
    strategy.declare_run_environment(run, **({"use_reduce_only": True} if run[0] == "b" else {}))
    engine = _engine(strategy, _bars(3))
    try:
        engine.run()
        statuses = {o.status.name for o in strategy.cache.orders() if o.is_reduce_only}
        held = _held(strategy)
    finally:
        engine.dispose()
    assert (statuses, held) == ({"CANCELED"}, [D("6")])


def test_another_stop_mode_is_stopped_as_before(tmp_path) -> None:
    def another_mode(s: _Logged) -> None:
        s._mode = SLTPMode.EXCHANGE

    assert _after_the_end(tmp_path, another_mode) == ("CANCELED", "CANCELED", [D("6")])


# ---- a second start of the same strategy -----------------------------------------------------


def test_a_second_start_does_not_go_by_the_first_ones_reconciliation(tmp_path) -> None:
    """It was about what the venue held then. The position closed since cannot be told from a
    query that failed."""
    seen: dict = {}

    def again(s: _Logged, _ctx) -> None:
        seen["first"] = s.reconciliation_confirmed
        _start_again(s, _nothing)
        seen["second"] = s.reconciliation_confirmed

    directory = _private(tmp_path.resolve() / "checkpoint")
    strategy = _strategy(tmp_path, {}, {1: again}, directory=directory)
    engine = _engine(strategy, _bars(3))
    try:
        engine.run()
    finally:
        engine.dispose()
    assert seen == {"first": "binance_perpetual", "second": None}


def test_a_reset_strategy_finds_its_closed_position_unconfirmed(tmp_path) -> None:
    """Flat at the second start with an open position on file: quarantined, not taken for
    closed."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    strategy = _Scripted(_config(tmp_path), _ENTER, _PRICES)
    strategy.declare_run_environment("testnet")
    strategy.declare_checkpoint_directory(directory)
    strategy.declare_reconciliation_confirmed("binance_perpetual")
    engine = _engine(strategy, _bars(3))
    reasons: list = []
    decide = strategy.on_strategy_stop
    strategy.on_strategy_stop = lambda: (reasons.append(strategy.block_reasons), decide())
    try:
        engine.run()
        engine.reset()  # the simulated venue forgets the position, the file does not
        strategy._script = {}
        engine.run()
    finally:
        engine.dispose()
    assert [{reason.name for reason, _key in found} for found in reasons] == [
        set(),
        {"QUARANTINED"},
    ]
