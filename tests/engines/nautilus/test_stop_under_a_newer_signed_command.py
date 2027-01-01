"""A stop that comes as a newer signed command, and what the node it replaces may still do.

The host, the toolkit strategy, the order gate and its boundary are the real ones, over a
simulated venue. Where a case says the gate is signed, the signed opening gate is the real
one as well, with its store, process lease and release from
``tests/test_opening_release_ack_transaction.py``; before anything is asserted the node is
shown to have run and been ready, the gate to be in the state the case names, and what is
held not to be dust. Elsewhere the gate is played by a double that opens and shuts.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from decimal import Decimal
from types import SimpleNamespace

import pytest
from structlog.testing import capture_logs

pytest.importorskip("nautilus_trader")

from nautilus_trader.model import OrderSide  # noqa: E402
from nautilus_trader.trading import Strategy  # noqa: E402

from custos.core.engine_protocol import (  # noqa: E402
    EngineFlattenNotAdmitted,
    EngineStopUnprotected,
)
from custos.core.execution_reservation_store import RunnerOpeningGateClosed  # noqa: E402
from tests._retiring_order_gate import record, release, signed_successor  # noqa: E402
from tests.engines.nautilus.test_protective_stops_through_the_host import (  # noqa: E402
    _dropped_on_this_thread,  # noqa: F401 - what a module of real strategies needs
    _entered,
    _over,
    _Runs,
)
from tests.engines.nautilus.test_runner_safety_execution_boundary import (  # noqa: E402
    DEPLOYMENT_INSTANCE_ID,
)
from tests.fixtures.leverage import account_at_the_signed_leverage  # noqa: E402, F401
from tests.test_opening_release_ack_transaction import opening as opening  # noqa: E402
from tests.toolkit.test_protective_slots_on_engine import _INSTRUMENT  # noqa: E402

D = Decimal
_STOPS = [(D("6"), D("90.0"))]


def _policy(position_policy: str, timeout: float = 60) -> dict:
    return {
        "schema_version": 1,
        "position_policy": position_policy,
        "confirmation_timeout_secs": timeout,
    }


@pytest.fixture
def runs(tmp_path, monkeypatch):
    made = _Runs(tmp_path, monkeypatch)
    yield made
    _over(made)


def _signed(runs: _Runs, opening) -> tuple:
    """Put the real signed gate in front of the node's boundary."""
    store, _registry, _lease, gate, *_ = opening
    runtime = runs.host._active_nodes[runs.instance]
    runtime.seen.ready = True
    assert runtime.has_run and runtime.seen.ready, "precondition: the node ran and was ready"
    runs.host.boundary.platform_opening_gate = gate
    runs.host._runner_safety_boundaries[runs.instance] = runs.host.boundary
    positions = list(runs.venue.cache.positions_open())
    assert runs.host._without_dust(runs.instance, runtime, positions) == positions, (
        "precondition: what is held is not dust"
    )
    return store, gate


def _verdict(runs: _Runs) -> str | None:
    with runs.host.boundary.dispatch_control() as verdict:
        return verdict


def _open(runs: _Runs) -> set:
    return {order.client_order_id for order in runs.venue.cache.orders_open()}


def _uncovered(runs: _Runs, strategy) -> None:
    """Withdraw the position's stop past the gate, as a venue that dropped it would."""
    (stop,) = _open(runs)
    Strategy.cancel_order(strategy, stop)
    runs.venue.tick()
    assert runs.held == [6.0] and runs.resting == []


def _declares(strategy, *, repair=None) -> list:
    """The strategy promises stops at the venue; its repairs are recorded."""
    repairs: list = []

    def repairs_protection() -> None:
        repairs.append(len(repairs))
        if repair is not None:
            repair(len(repairs))

    strategy.rests_exchange_protection = lambda: True
    strategy.repair_protection = repairs_protection
    return repairs


async def _settled(turns: int = 5) -> None:
    """Let the done-callback of a run that ended come to it."""
    for _ in range(turns):
        await asyncio.sleep(0)


def _stop_order(strategy, quantity: int = 6):
    return strategy.order_factory.stop_market(
        instrument_id=_INSTRUMENT.id,
        order_side=OrderSide.SELL,
        quantity=_INSTRUMENT.make_qty(quantity),
        trigger_price=_INSTRUMENT.make_price(D("90")),
        reduce_only=True,
    )


def _sells_since(runs: _Runs, before: set) -> list:
    return [
        order
        for order in runs.venue.cache.orders()
        if order.client_order_id not in before and order.side == OrderSide.SELL
    ]


# ---- a flatten under a newer signed stop ------------------------------------------------------


@pytest.mark.parametrize("seen_ready", [True, False], ids=["seen ready", "not seen ready"])
async def test_a_released_node_flattens_with_reduce_only_orders_under_a_newer_stop(
    runs, opening, seen_ready
) -> None:
    """Also where this host has not seen the run ready: what was released may close."""
    await _entered(runs, policy=_policy("flatten"))
    store, gate = _signed(runs, opening)
    await release(opening)
    runs.host._active_nodes[runs.instance].seen.ready = seen_ready
    await record(store, signed_successor(2, "stopped"))
    assert _verdict(runs) == "superseded_released"
    before = {order.client_order_id for order in runs.venue.cache.orders()}

    await asyncio.wait_for(runs.stop(), timeout=10)

    assert (runs.held, runs.resting) == ([], [])
    sells = _sells_since(runs, before)
    assert sells and all(order.is_reduce_only for order in sells), "no plain close went out"


@pytest.mark.parametrize("answer", ["plain", "cannot say"])
async def test_a_close_that_would_be_plain_withdraws_no_stop_under_a_newer_stop(
    runs, opening, answer
) -> None:
    """On a margin account the retiring node may send reduce-only orders only. The toolkit
    would close with a plain one, or cannot say which it would send, so no stop is
    withdrawn for it and the stop fails."""
    strategy = await _entered(runs, policy=_policy("flatten"))
    store, _gate = _signed(runs, opening)
    await release(opening)
    await record(store, signed_successor(2, "stopped"))
    asked: list = []
    if answer == "plain":
        strategy.plans_plain_close = lambda instrument_id: asked.append(instrument_id) or True
    else:
        strategy.plans_plain_close = None
    cancels: list = []
    cancel = strategy.cancel_order
    strategy.cancel_order = lambda *args, **options: (
        cancels.append(args) or cancel(*args, **options)
    )

    with capture_logs() as events:
        with pytest.raises(EngineFlattenNotAdmitted) as refused:
            await asyncio.wait_for(runs.stop(), timeout=10)

    assert refused.value.reason_code == "superseded_plain_order"
    assert refused.value.protection_withdrawn is False
    assert refused.value.position_protected is True
    assert cancels == [] and (runs.held, runs.stops) == ([6.0], _STOPS)
    assert asked == ([_INSTRUMENT.id] if answer == "plain" else [])
    (said,) = [e for e in events if e["event"] == "nt_shutdown_flatten_not_admitted"]
    assert said["reason_code"] == "superseded_plain_order"


async def test_a_venue_refusal_of_reduce_only_for_this_position_keeps_every_stop(
    runs, opening
) -> None:
    """As the toolkit records it when the venue refused a reduce-only close of the position
    now held: its next close would be the one plain attempt."""
    strategy = await _entered(runs, policy=_policy("flatten"))
    strategy.order_tracker_for(_INSTRUMENT.id).record_reduce_only_refusal()
    assert strategy.plans_plain_close(_INSTRUMENT.id) is True
    store, _gate = _signed(runs, opening)
    await release(opening)
    await record(store, signed_successor(2, "stopped"))

    with pytest.raises(EngineFlattenNotAdmitted) as refused:
        await asyncio.wait_for(runs.stop(), timeout=10)

    assert (refused.value.reason_code, refused.value.protection_withdrawn) == (
        "superseded_plain_order",
        False,
    )
    assert (runs.held, runs.stops) == ([6.0], _STOPS)


async def test_containment_under_a_newer_command_sends_no_plain_close_and_keeps_the_stop(
    runs, opening
) -> None:
    """Released, retiring, margin, and the venue refused reduce-only for this position: the
    toolkit's plain close is refused by the gate before anything reaches the venue."""
    strategy = await _entered(runs, policy=_policy("preserve"))
    strategy.order_tracker_for(_INSTRUMENT.id).record_reduce_only_refusal()
    store, _gate = _signed(runs, opening)
    await release(opening)
    await record(store, signed_successor(2, "stopped"))
    before = {order.client_order_id for order in runs.venue.cache.orders()}

    with capture_logs() as events:
        await runs.host.flatten_positions(runs.instance, "containment")

    assert (runs.held, runs.stops) == ([6.0], _STOPS)
    assert [o for o in _sells_since(runs, before) if not o.is_reduce_only] == []
    # Beside a stop for all of it, a plain close for six cannot be proven to only reduce.
    assert {r.reason_code for r in runs.host.refusals} == {"superseded_risk_increasing"}
    assert "nt_containment_confirmed" not in [e["event"] for e in events]


async def test_a_close_that_would_be_reduce_only_is_asked_about_as_one(runs, opening) -> None:
    """The control of the case above: the same node, the same command, a close that the
    toolkit sends reduce-only."""
    strategy = await _entered(runs, policy=_policy("flatten"))
    store, _gate = _signed(runs, opening)
    await release(opening)
    await record(store, signed_successor(2, "stopped"))
    strategy.plans_plain_close = lambda _instrument_id: False

    await asyncio.wait_for(runs.stop(), timeout=10)

    assert (runs.held, runs.resting) == ([], [])


def _strategy(**methods) -> SimpleNamespace:
    return SimpleNamespace(**methods)


@pytest.mark.parametrize(
    ("strategies", "plain"),
    [
        # NautilusTrader's own close, which is reduce-only.
        ((_strategy(close_all_positions=lambda *_a: None),), False),
        # A close with a fallback the host cannot ask about may be plain.
        ((_strategy(close_all_positions_with_fallback=lambda *_a: None),), True),
        (
            (
                _strategy(
                    close_all_positions_with_fallback=lambda *_a: None,
                    plans_plain_close=lambda _i: False,
                ),
            ),
            False,
        ),
        (
            (
                _strategy(
                    close_all_positions_with_fallback=lambda *_a: None,
                    plans_plain_close=lambda _i: True,
                ),
            ),
            True,
        ),
        (
            (
                _strategy(
                    close_all_positions_with_fallback=lambda *_a: None,
                    plans_plain_close=lambda _i: 1 / 0,
                ),
            ),
            True,
        ),
    ],
    ids=["native", "fallback without query", "reduce-only", "plain", "query fails"],
)
def test_the_close_form_the_host_asks_about_is_that_of_the_close_it_calls(
    strategies, plain
) -> None:
    from custos.engines.nautilus.host import NtTradingNodeHost

    held = [SimpleNamespace(instrument_id="BTCUSDT-PERP.BINANCE")]
    assert NtTradingNodeHost._close_would_be_plain("instance", strategies, held) is plain


# ---- a node never released, and a node waiting for its release --------------------------------


@pytest.mark.parametrize("covered", [True, False], ids=["covered", "uncovered"])
async def test_a_ready_node_never_released_stops_as_preserve_under_a_newer_command(
    runs, opening, covered
) -> None:
    strategy = await _entered(runs, policy=_policy("flatten"))
    if not covered:
        _uncovered(runs, strategy)
    repairs = _declares(strategy)
    store, gate = _signed(runs, opening)
    assert gate.current_trading_gate() == "awaiting_release", "precondition: never released"
    await record(store, signed_successor(2, "stopped"))
    assert _verdict(runs) == "superseded_unreleased"

    with capture_logs() as events:
        await asyncio.wait_for(runs.stop(), timeout=10)

    assert runs.held == [6.0]
    assert runs.stops == (_STOPS if covered else [])
    names = [e["event"] for e in events]
    (left,) = [e for e in events if e["event"] == "nt_shutdown_flatten_left_as_preserve"]
    assert left["reason_code"] == "opening_gate_superseded"
    assert "nt_shutdown_preserve_confirmed" in names
    uncovered = [e for e in events if e["event"] == "nt_shutdown_preserve_unprotected"]
    if covered:
        assert uncovered == []
    else:
        (said,) = uncovered
        assert (said["log_level"], said["can_place_protection"]) == ("error", False)
        assert said["reason_code"] == "opening_gate_superseded"
        assert repairs, "the strategy was asked to place the stop all the same"


async def test_a_local_stop_waiting_for_the_release_confirms_an_uncovered_position_at_error(
    runs, opening
) -> None:
    strategy = await _entered(runs, policy=_policy("preserve"))
    _uncovered(runs, strategy)
    _declares(strategy)
    _store, gate = _signed(runs, opening)
    assert gate.current_trading_gate() == "awaiting_release", "precondition: not released"

    with capture_logs() as events:
        await asyncio.wait_for(runs.stop(), timeout=10)

    (said,) = [e for e in events if e["event"] == "nt_shutdown_preserve_unprotected"]
    assert (said["log_level"], said["reason_code"]) == ("error", "awaiting_opening_release")
    assert said["can_place_protection"] is False
    assert runs.held == [6.0] and not runs.host.attached(runs.instance)
    # Confirmed under a certain reason: it is not held against the next stop.
    assert not runs.host.preserve_unprotected(runs.instance)


# ---- a preserve stop waits for the cover --------------------------------------------------------


async def test_a_preserve_stop_under_a_newer_command_waits_for_the_stop_it_places(
    runs, opening
) -> None:
    strategy = await _entered(runs, policy=_policy("preserve"))
    # The toolkit's own timer would place the stop first; here only the case does.
    strategy._unprotected._look = lambda _ctx: None
    _uncovered(runs, strategy)
    store, _gate = _signed(runs, opening)
    await release(opening)
    await record(store, signed_successor(2, "stopped"))
    assert _verdict(runs) == "superseded_released"
    order_gate_submit = strategy.submit_order
    repairs = _declares(
        strategy,
        repair=lambda count: order_gate_submit(_stop_order(strategy)) if count == 3 else None,
    )

    with capture_logs() as events:
        await asyncio.wait_for(runs.stop(), timeout=10)

    assert len(repairs) >= 3
    assert (runs.held, [quantity for quantity, _price in runs.stops]) == ([6.0], [D("6")])
    names = [e["event"] for e in events]
    assert "nt_shutdown_preserve_confirmed" in names
    assert "nt_shutdown_preserve_unprotected" not in names


async def test_the_toolkit_puts_back_the_stop_the_venue_dropped_before_a_newer_stop_is_confirmed(
    runs, opening
) -> None:
    """End to end with the toolkit's own repair: its strategy-priced stop is gone from the
    venue, the newer signed stop keeps the position, and is confirmed once the stop the
    toolkit places again rests for all of it."""
    strategy = await _entered(runs, policy=_policy("preserve"))
    assert strategy.rests_exchange_protection() is True
    _uncovered(runs, strategy)
    store, _gate = _signed(runs, opening)
    await release(opening)
    await record(store, signed_successor(2, "stopped"))

    with capture_logs() as events:
        await asyncio.wait_for(runs.stop(), timeout=20)

    assert runs.held == [6.0]
    assert [quantity for quantity, _price in runs.stops] == [D("6")]
    names = [e["event"] for e in events]
    assert "nt_shutdown_preserve_confirmed" in names
    assert "nt_shutdown_preserve_unprotected" not in names


async def test_a_preserve_stop_that_sees_no_cover_in_time_fails_and_the_node_runs_on(
    runs,
) -> None:
    strategy = await _entered(runs, policy=_policy("preserve", timeout=1))
    _uncovered(runs, strategy)
    repairs = _declares(strategy)

    with capture_logs() as events:
        with pytest.raises(EngineStopUnprotected) as uncovered:
            await asyncio.wait_for(runs.stop(), timeout=10)

    assert uncovered.value.node_ended is False
    assert repairs and runs.host.attached(runs.instance)
    (said,) = [e for e in events if e["event"] == "nt_shutdown_preserve_unprotected"]
    assert (said["log_level"], said["can_place_protection"]) == ("error", True)

    # The failure is not forgotten while the run goes on. It ends before the next delivery,
    # the position still bare: that stop finds nothing running and fails all the same.
    runtime = runs.host._active_nodes[runs.instance]
    runs.venue.run_error = RuntimeError("the run ended")
    await asyncio.wait({runtime.task}, timeout=5)
    await _settled()
    assert not runs.host.attached(runs.instance) and runs.held == [6.0]
    assert runs.host.preserve_unprotected(runs.instance)
    with capture_logs() as events:
        boundary = await runs.host.stop_at_boundary(runs.instance)
    assert not boundary.node_was_running and not boundary.stopped_gracefully
    assert "nt_stop_preserve_still_unprotected" in [e["event"] for e in events]


async def test_a_later_stop_that_sees_the_cover_settles_an_earlier_failure(runs) -> None:
    strategy = await _entered(runs, policy=_policy("preserve", timeout=1))
    _uncovered(runs, strategy)
    order_gate_submit = strategy.submit_order
    placing: list = []
    _declares(
        strategy,
        repair=lambda _count: order_gate_submit(_stop_order(strategy)) if placing else None,
    )
    with pytest.raises(EngineStopUnprotected):
        await asyncio.wait_for(runs.stop(), timeout=10)
    placing.append(True)
    await asyncio.wait_for(runs.stop(), timeout=10)
    assert not runs.host.attached(runs.instance)
    assert not runs.host.preserve_unprotected(runs.instance)


@pytest.mark.parametrize("how", ["unreadable", "cancelled"])
async def test_a_run_that_ends_after_its_preserve_could_not_finish_is_remembered(
    runs, monkeypatch, how
) -> None:
    """The stop saw the position bare and then could not read the venue again, or was
    cancelled; the run ends. Nothing then shows the cover, so the next stop must not pass."""
    host = runs.host
    strategy = await _entered(runs, policy=_policy("preserve", timeout=5))
    _uncovered(runs, strategy)
    runtime = host._active_nodes[runs.instance]
    seen = _declares(strategy)

    if how == "unreadable":
        reads = host._open_venue_state

        def unreadable_once_over(node_runtime):
            if len(seen) >= 3:
                runs.venue.run_error = RuntimeError("the run ended")
            if node_runtime.task.done():
                raise RuntimeError("shutdown venue state could not be confirmed")
            return reads(node_runtime)

        monkeypatch.setattr(host, "_open_venue_state", unreadable_once_over)
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(runs.stop(), timeout=10)
        monkeypatch.undo()
    else:
        stopping = asyncio.create_task(runs.stop())
        while len(seen) < 3:
            await asyncio.sleep(0)
        stopping.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stopping
        runs.venue.run_error = RuntimeError("the run ended")
    await asyncio.wait({runtime.task}, timeout=5)
    await _settled()
    assert not host.attached(runs.instance)
    assert host.preserve_unprotected(runs.instance)
    boundary = await host.stop_at_boundary(runs.instance)
    assert not boundary.stopped_gracefully


async def test_a_reading_with_nothing_held_but_an_entry_resting_settles_nothing(runs) -> None:
    """Nothing is held and an entry rests, so the stop withdraws it. Before its cancel is
    answered the run ends and the venue cannot be read again; the entry may still fill, and
    nothing would place a stop for what it opens. No reading let the stop be confirmed, so
    the next one must not pass."""
    host = runs.host
    strategy = await runs.deploy(policy=_policy("preserve", timeout=5))
    for _ in range(3):
        await runs.bar()
    entry = strategy.order_factory.limit(
        instrument_id=_INSTRUMENT.id,
        order_side=OrderSide.BUY,
        quantity=_INSTRUMENT.make_qty(1),
        price=_INSTRUMENT.make_price(D("50")),
    )
    Strategy.submit_order(strategy, entry)
    runs.venue.tick()
    assert runs.held == [] and _open(runs) == {entry.client_order_id}
    _declares(strategy)
    cancels: list = []
    strategy.cancel_order = lambda order_id, *_args, **_options: cancels.append(order_id)
    runtime = host._active_nodes[runs.instance]
    reads = host._open_venue_state
    readings: list = []

    def fills_then_unreadable(node_runtime):
        readings.append(len(readings))
        if len(readings) == 1:
            return reads(node_runtime)
        runs.venue.run_error = RuntimeError("the run ended")
        raise RuntimeError("shutdown venue state could not be confirmed")

    host._open_venue_state = fills_then_unreadable
    try:
        with pytest.raises(RuntimeError, match="could not be confirmed"):
            await asyncio.wait_for(runs.stop(), timeout=10)
    finally:
        del host._open_venue_state
    assert cancels[:1] == [entry.client_order_id], "the stop was to withdraw the entry"
    await asyncio.wait({runtime.task}, timeout=5)
    await _settled()
    assert not host.attached(runs.instance) and runs.held == []
    assert entry.client_order_id in _open(runs), "the entry rests on, and may fill unguarded"
    assert host.preserve_unprotected(runs.instance)
    boundary = await host.stop_at_boundary(runs.instance)
    assert not boundary.stopped_gracefully


async def test_a_stop_that_never_read_the_venue_leaves_a_run_that_ends_unprotected(runs) -> None:
    """The first reading of the venue fails and the run ends: nothing ever showed the
    cover."""
    host = runs.host
    strategy = await _entered(runs, policy=_policy("preserve", timeout=5))
    _uncovered(runs, strategy)
    _declares(strategy)
    runtime = host._active_nodes[runs.instance]

    def unreadable(_node_runtime):
        runs.venue.run_error = RuntimeError("the run ended")
        raise RuntimeError("shutdown venue state could not be confirmed")

    host._open_venue_state = unreadable
    try:
        with pytest.raises(RuntimeError, match="could not be confirmed"):
            await asyncio.wait_for(runs.stop(), timeout=10)
    finally:
        del host._open_venue_state
    await asyncio.wait({runtime.task}, timeout=5)
    await _settled()
    assert not host.attached(runs.instance) and runs.held == [6.0]
    assert host.preserve_unprotected(runs.instance)


async def test_a_run_that_is_over_counts_before_its_node_is_let_go(runs) -> None:
    """The run has ended and the host has not yet let its node go: what was left uncovered
    is already out of reach."""
    host = runs.host
    strategy = await _entered(runs, policy=_policy("preserve", timeout=1))
    _uncovered(runs, strategy)
    _declares(strategy)
    with pytest.raises(EngineStopUnprotected):
        await asyncio.wait_for(runs.stop(), timeout=10)
    runtime = host._active_nodes[runs.instance]
    assert not host.preserve_unprotected(runs.instance), "the run goes on and may cover it"

    ended: list = []
    host._on_node_task_done = lambda instance, task: ended.append((instance, task))
    try:
        runs.venue.run_error = RuntimeError("the run ended")
        await asyncio.wait({runtime.task}, timeout=5)
        await _settled()
        assert ended and host._active_nodes.get(runs.instance) is runtime, (
            "precondition: the run is over and its node not let go yet"
        )
        assert host.preserve_unprotected(runs.instance)
    finally:
        del host._on_node_task_done
    for instance, task in ended:
        host._on_node_task_done(instance, task)
    await _settled()
    assert not host.attached(runs.instance) and host.preserve_unprotected(runs.instance)


async def test_a_flatten_that_closes_everything_settles_an_earlier_preserve_left_uncovered(
    runs,
) -> None:
    """A flatten went as a preserve, which saw no cover in time, and the run went on. A later
    flatten of the same run closes everything: nothing is held that could lack a stop."""
    host = runs.host
    strategy = await _entered(runs, policy=_policy("flatten", timeout=1))
    _uncovered(runs, strategy)
    _declares(strategy)
    out_of_reach = host._close_out_of_reach
    asked: list = []

    def out_of_reach_at_first(instance, runtime):
        asked.append(instance)
        if len(asked) == 1:
            return "execution_control_unavailable"
        return out_of_reach(instance, runtime)

    host._close_out_of_reach = out_of_reach_at_first
    with capture_logs() as events:
        with pytest.raises(EngineStopUnprotected):
            await asyncio.wait_for(runs.stop(), timeout=10)
    assert "nt_shutdown_flatten_left_as_preserve" in [e["event"] for e in events]
    assert host.attached(runs.instance)

    await asyncio.wait_for(runs.stop(), timeout=10)
    assert runs.held == [] and not host.attached(runs.instance)
    assert not host.preserve_unprotected(runs.instance)
    boundary = await host.stop_at_boundary(runs.instance)
    assert boundary.stopped_gracefully


@pytest.mark.parametrize(
    "price", ["100", "200"], ids=["too small at the runner's price", "tradable at it"]
)
async def test_a_holding_the_strategy_finds_too_small_is_left_only_where_the_runner_agrees(
    runs, price
) -> None:
    """On a venue that does not count dust as flat, 0.06 is held without a stop. The
    strategy prices it at its newest bar, 100: worth 6, under the minimum order of 10, so it
    places no stop and says the holding needs none. At the runner's own price of 100 it is
    too small as well, and the stop does not wait for it. Where the price has moved to 200
    since that bar, it is worth 12 and could be sold: the stop waits for its stop."""
    host = runs.host
    host._portfolio_snapshot_provider._dust_counts_as_flat = lambda _venue: False
    strategy = await _entered(runs, policy=_policy("preserve", timeout=1))
    sale = strategy.order_factory.market(
        instrument_id=_INSTRUMENT.id,
        order_side=OrderSide.SELL,
        quantity=_INSTRUMENT.make_qty(D("5.94")),
        reduce_only=True,
    )
    Strategy.submit_order(strategy, sale)
    runs.venue.tick()
    for stop in _open(runs):
        Strategy.cancel_order(strategy, stop)
    runs.venue.tick(price)
    assert (runs.held, runs.resting) == ([pytest.approx(0.06)], [])
    _declares(strategy)
    assert strategy.needs_protection(_INSTRUMENT.id) is False, "priced at the bar, it is dust"

    with capture_logs() as events:
        if price == "100":
            await asyncio.wait_for(runs.stop(), timeout=10)
        else:
            with pytest.raises(EngineStopUnprotected):
                await asyncio.wait_for(runs.stop(), timeout=10)

    names = [e["event"] for e in events]
    if price == "100":
        assert "nt_shutdown_preserve_confirmed" in names
        (said,) = [e for e in events if e["event"] == "nt_shutdown_preserve_dust_left_unprotected"]
        assert said["instrument_ids"] == [str(_INSTRUMENT.id)]
        assert not host.preserve_unprotected(runs.instance)
    else:
        assert "nt_shutdown_preserve_confirmed" not in names
        assert "nt_shutdown_preserve_dust_left_unprotected" not in names
        (said,) = [e for e in events if e["event"] == "nt_shutdown_preserve_dust_not_confirmed"]
        assert (said["log_level"], said["instrument_ids"]) == ("warning", [str(_INSTRUMENT.id)])
    assert runs.held == [pytest.approx(0.06)]


@pytest.mark.parametrize("needs", [False, True], ids=["said too small", "to protect"])
async def test_a_tradable_holding_is_waited_for_whatever_its_strategy_says(runs, needs) -> None:
    """Six held and worth 600: whether the strategy says it needs a stop or not, the
    runner finds it tradable and waits for its stop."""
    strategy = await _entered(runs, policy=_policy("preserve", timeout=1))
    _uncovered(runs, strategy)
    _declares(strategy)
    asked: list = []
    strategy.needs_protection = lambda instrument_id: asked.append(str(instrument_id)) or needs

    with capture_logs() as events:
        with pytest.raises(EngineStopUnprotected):
            await asyncio.wait_for(runs.stop(), timeout=10)

    assert asked and set(asked) == {str(_INSTRUMENT.id)}
    names = [e["event"] for e in events]
    assert "nt_shutdown_preserve_confirmed" not in names
    assert "nt_shutdown_preserve_dust_left_unprotected" not in names
    assert names.count("nt_shutdown_preserve_dust_not_confirmed") == (0 if needs else 1)


async def test_a_covered_position_is_confirmed_at_once_even_where_the_repair_fails(
    runs,
) -> None:
    strategy = await _entered(runs, policy=_policy("preserve", timeout=5))

    def fails(_count: int) -> None:
        raise RuntimeError("no stop could be built")

    repairs = _declares(strategy, repair=fails)
    with capture_logs() as events:
        await asyncio.wait_for(runs.stop(), timeout=10)

    assert repairs and runs.stops == _STOPS
    failed = [e for e in events if e["event"] == "nt_shutdown_protection_repair_failed"]
    assert failed and failed[0]["error_type"] == "RuntimeError"
    assert "nt_shutdown_preserve_confirmed" in [e["event"] for e in events]


@pytest.mark.parametrize("declaration", [False, None], ids=["declares none", "says nothing"])
async def test_a_strategy_that_promises_no_venue_stops_is_not_held_to_them(
    runs, declaration
) -> None:
    strategy = await _entered(runs, policy=_policy("preserve", timeout=5))
    _uncovered(runs, strategy)
    repairs: list = []
    strategy.rests_exchange_protection = (lambda: False) if declaration is False else None
    strategy.repair_protection = lambda: repairs.append(1)

    with capture_logs() as events:
        await asyncio.wait_for(runs.stop(), timeout=10)

    assert repairs == [] and runs.held == [6.0]
    (said,) = [e for e in events if e["event"] == "nt_shutdown_preserve_protection_unchecked"]
    assert said["log_level"] == "warning"
    assert "nt_shutdown_preserve_unprotected" not in [e["event"] for e in events]


async def test_a_run_that_ends_while_its_stop_waits_for_cover_fails_later_stops(runs) -> None:
    host = runs.host
    strategy = await _entered(runs, policy=_policy("preserve"))
    _uncovered(runs, strategy)

    def ends(count: int) -> None:
        if count == 3:
            runs.venue.run_error = RuntimeError("the run ended")

    _declares(strategy, repair=ends)
    with pytest.raises(EngineStopUnprotected) as uncovered:
        await asyncio.wait_for(runs.stop(), timeout=10)
    assert uncovered.value.node_ended is True
    assert host.preserve_unprotected(runs.instance)

    with capture_logs() as events:
        boundary = await host.stop_at_boundary(runs.instance)
    assert not boundary.node_was_running and not boundary.stopped_gracefully
    assert "nt_stop_preserve_still_unprotected" in [e["event"] for e in events]
    assert host.preserve_unprotected(runs.instance)

    # Only a run of the instance that is ready again takes it over.
    await runs.deploy(policy=_policy("preserve"))
    assert host.preserve_unprotected(runs.instance)

    async def ready(*_args):
        from custos.core.engine_protocol import EngineReadinessChecks

        return EngineReadinessChecks.all_ready()

    host._readiness_checks = ready
    await host.wait_ready(host._lifecycle_authorities[runs.instance], timeout_secs=1)
    assert not host.preserve_unprotected(runs.instance)


async def test_a_plain_sale_let_out_before_the_newer_command_is_withdrawn_before_the_stop_ends(
    runs, opening
) -> None:
    """Six held, a plain sale of six let out while released, and the reduce-only stop of six
    beside it. Together they could sell twelve; the sale cannot be proven to only reduce,
    so the preserving stop withdraws it and is confirmed once the venue says it is gone."""
    strategy = await _entered(runs, policy=_policy("preserve"))
    store, _gate = _signed(runs, opening)
    await release(opening)
    sale = strategy.order_factory.limit(
        instrument_id=_INSTRUMENT.id,
        order_side=OrderSide.SELL,
        quantity=_INSTRUMENT.make_qty(6),
        price=_INSTRUMENT.make_price(D("150")),
    )
    assert strategy.submit_order(sale) is not False
    runs.venue.tick()
    assert sale.client_order_id in _open(runs)
    await record(store, signed_successor(2, "stopped"))
    assert _verdict(runs) == "superseded_released"
    _declares(strategy)

    with capture_logs() as events:
        await asyncio.wait_for(runs.stop(), timeout=10)

    assert runs.venue.cache.order(sale.client_order_id).is_closed
    assert (runs.held, runs.stops) == ([6.0], _STOPS)
    assert "nt_shutdown_preserve_confirmed" in [e["event"] for e in events]


async def test_a_node_never_released_keeps_its_stops_in_containment_and_loses_them_to_an_emergency_close(  # noqa: E501
    runs, opening
) -> None:
    """Under a newer command it may only cancel. Containment cancels what could add risk,
    keeps the stop and cannot close; an emergency close cancels the stop first and then
    cannot close either, which is a known limit of it."""
    strategy = await _entered(runs, policy=_policy("preserve"))
    entry = strategy.order_factory.limit(
        instrument_id=_INSTRUMENT.id,
        order_side=OrderSide.BUY,
        quantity=_INSTRUMENT.make_qty(1),
        price=_INSTRUMENT.make_price(D("50")),
    )
    Strategy.submit_order(strategy, entry)
    runs.venue.tick()
    store, gate = _signed(runs, opening)
    assert gate.current_trading_gate() == "awaiting_release", "precondition: never released"
    await record(store, signed_successor(2, "stopped"))
    assert _verdict(runs) == "superseded_unreleased"

    await runs.host.flatten_positions(runs.instance, "containment")
    assert runs.venue.cache.order(entry.client_order_id).is_closed
    assert (runs.held, runs.stops) == ([6.0], _STOPS)
    assert {r.reason_code for r in runs.host.refusals} == {"opening_gate_superseded"}

    strategy.emergency_close()
    runs.venue.tick()
    assert (runs.held, runs.stops) == ([6.0], [])


def test_a_new_process_does_not_remember_a_run_that_ended_uncovered() -> None:
    """The memory lives as long as the process. After a restart the next signed stop finds
    nothing running and is recorded as one that found no node."""
    from custos.engines.nautilus.host import NtTradingNodeHost

    earlier = NtTradingNodeHost()
    earlier._unprotected_preserves.add("instance")
    assert earlier.preserve_unprotected("instance")
    assert not NtTradingNodeHost().preserve_unprotected("instance")


# ---- a gate that cannot be read, or that this node no longer holds ------------------------------


class _Gate:
    """The signed opening gate as far as the boundary asks it, without a process lease."""

    authority = SimpleNamespace(
        deployment_instance_id=DEPLOYMENT_INSTANCE_ID, trading_mode="testnet"
    )

    def __init__(self) -> None:
        self.unreadable = 0
        self.held = True
        self.check_fails = False

    @contextmanager
    def order_dispatch_control(self, verdicts):
        if self.unreadable:
            self.unreadable -= 1
            raise RuntimeError("the gate could not be read")
        if not self.held:
            raise RuntimeError("opening gate differs from current signed authority")
        token = verdicts.push("released")
        try:
            yield verdicts.current
        finally:
            verdicts.pop(token)

    def assert_released(self) -> None:
        if self.check_fails:
            raise RuntimeError("the release could not be checked")
        if not self.held:
            raise RunnerOpeningGateClosed("execution_control_unavailable")

    def defer_refusal(self, _callback) -> bool:
        return False


def _doubled(runs: _Runs) -> _Gate:
    gate = _Gate()
    runs.host._active_nodes[runs.instance].seen.ready = True
    runs.host.boundary.platform_opening_gate = gate
    runs.host._runner_safety_boundaries[runs.instance] = runs.host.boundary
    return gate


@pytest.mark.parametrize(
    ("fault", "covered", "confirmed"),
    [
        ("read once", True, True),
        ("unreadable", False, False),
        ("not held", False, False),
        ("not held", True, True),
        ("check fails", False, False),
    ],
)
async def test_a_gate_fault_while_the_stop_waits_for_cover(runs, fault, covered, confirmed) -> None:
    """Only a gate that is certain to let nothing out excuses the cover; one that cannot be
    read, or that a node without its lease no longer holds, does not."""
    strategy = await _entered(runs, policy=_policy("preserve", timeout=1))
    if not covered:
        _uncovered(runs, strategy)
    _declares(strategy)
    gate = _doubled(runs)
    if fault == "read once":
        gate.unreadable = 1
    elif fault == "check fails":
        gate.check_fails = True
    elif fault == "unreadable":
        gate.unreadable = 10**9
    else:
        gate.held = False

    if confirmed:
        await asyncio.wait_for(runs.stop(), timeout=10)
        assert not runs.host.attached(runs.instance)
    else:
        with pytest.raises(EngineStopUnprotected):
            await asyncio.wait_for(runs.stop(), timeout=10)
        assert runs.host.attached(runs.instance)
        gate.unreadable, gate.held, gate.check_fails = 0, True, False
        Strategy.submit_order(strategy, _stop_order(strategy))
        runs.venue.tick()
        await asyncio.wait_for(runs.stop(), timeout=10)


# ---- which resting orders the host keeps ------------------------------------------------------
#
# The cache is a double here so a case can say exactly what rests; the semantics reading it
# and the host's judgement are the production ones.

from custos.core.order_reservation_boundary import ReductionClaims  # noqa: E402
from custos.engines.nautilus.host import NtTradingNodeHost  # noqa: E402
from tests._retiring_order_gate import INSTRUMENT, Cache, order  # noqa: E402


class _Book(Cache):
    """The cache double, with the groups the host reads of it."""

    def orders_open(self, instrument_id=None):
        return [o for o in self.orders(instrument_id) if o.status in {"ACCEPTED", "PENDING"}]

    def orders_inflight(self, instrument_id=None):
        return [o for o in self.orders(instrument_id) if o.status == "SUBMITTED"]

    def orders_emulated(self, instrument_id=None):
        return []


def _resting(book: _Book, name: str, *, status: str = "ACCEPTED", **fields):
    made = order(name, **fields)
    made.status = status
    for key, value in fields.get("extra", {}).items():
        setattr(made, key, value)
    return book.rest(made)


def _stop(book: _Book, name: str, quantity: str, **fields):
    return _resting(book, name, quantity=quantity, order_type="STOP_MARKET", **fields)


def _target(book: _Book, name: str, quantity: str, **fields):
    return _resting(book, name, quantity=quantity, order_type="LIMIT", price="150", **fields)


def _judged(
    book: _Book, *, claims: ReductionClaims | None = None, unprotected: frozenset = frozenset()
) -> list[str]:
    host = NtTradingNodeHost()
    if claims is not None:
        host._runner_safety_boundaries["instance"] = SimpleNamespace(
            reduction_claims=lambda _instrument_id: claims
        )
    _positions, orders = host._open_venue_state(SimpleNamespace(cache=book))
    runtime = SimpleNamespace(cache=book)
    adding = (
        host._risk_increasing_orders("instance", runtime, orders, unprotected)
        if unprotected
        else host._risk_increasing_orders("instance", runtime, orders)
    )
    return [str(o.client_order_id) for o in adding]


def test_stops_claim_the_position_before_take_profits_whatever_the_cache_order() -> None:
    """A spot account rests a stop and a take-profit for each fill, all plain orders."""
    book = _Book(position="2")
    _stop(book, "SL-1", "1")
    _target(book, "TP-1", "1")
    _stop(book, "SL-2", "1")
    _target(book, "TP-2", "1")
    assert _judged(book) == ["TP-1", "TP-2"]


def test_a_stop_placed_again_after_the_take_profits_still_claims_first() -> None:
    book = _Book(position="2")
    _stop(book, "SL-1", "1")
    _target(book, "TP-1", "1")
    _target(book, "TP-2", "1")
    _stop(book, "SL-3", "1")
    assert _judged(book) == ["TP-1", "TP-2"]


@pytest.mark.parametrize(
    "rest",
    [
        lambda book: _stop(book, "SL", "6"),
        lambda book: _stop(book, "SL", "8", filled="2"),
        lambda book: (_stop(book, "SL-1", "4"), _stop(book, "SL-2", "2")),
    ],
    ids=["one whole stop", "what is left covers", "two that add up"],
)
def test_plain_stops_that_fit_the_position_are_kept(rest) -> None:
    book = _Book(position="6")
    rest(book)
    assert _judged(book) == []


def test_room_left_by_the_stops_keeps_a_take_profit_only_while_the_position_is_covered() -> None:
    book = _Book(position="6")
    _stop(book, "SL", "2")
    _target(book, "TP", "2")
    assert _judged(book) == []
    # Uncovered, the take-profit gives its room to the stop still to be placed.
    assert _judged(book, unprotected=frozenset({INSTRUMENT})) == ["TP"]


def test_a_take_profit_being_cancelled_still_claims_until_the_venue_says_it_is_gone() -> None:
    book = _Book(position="2")
    _stop(book, "SL", "1")
    pending = _target(book, "TP", "1", status="PENDING")
    pending.is_pending_cancel = True
    _target(book, "TP-2", "1")
    assert _judged(book) == ["TP-2"]
    pending.is_closed = True
    assert _judged(book) == []


@pytest.mark.parametrize(
    ("rest", "adding"),
    [
        # A reduce-only order sized in quote currency: the room is in another unit.
        (lambda book: _resting(book, "RO-Q", quantity="10", reduce_only=True, quote=True), ["S"]),
        # One a native close just built, not sent yet, counts by what it may fill.
        (
            lambda book: _resting(
                book, "RO-I", quantity="20", reduce_only=True, status="INITIALIZED"
            ),
            ["S"],
        ),
        (lambda book: None, []),
    ],
    ids=["quote reduce-only", "initialized reduce-only", "control"],
)
def test_a_plain_sale_is_kept_only_where_the_room_can_be_proven(rest, adding) -> None:
    book = _Book(position="100")
    rest(book)
    _resting(book, "S", quantity="90")
    assert _judged(book) == adding


def test_an_amendment_no_gate_registered_leaves_the_order_unproven() -> None:
    book = _Book(position="6")
    amended = _resting(book, "S", quantity="2")
    amended.is_pending_update = True
    assert _judged(book) == ["S"]
    registered = ReductionClaims(by_order={"S": D("4")}, registered_modifications=frozenset({"S"}))
    assert _judged(book, claims=registered) == []
    # It counts at the larger of its two outcomes.
    _resting(book, "S-2", quantity="3")
    assert _judged(book, claims=registered) == ["S-2"]


def test_a_close_the_gate_claims_and_the_cache_does_not_hold_counts_first() -> None:
    book = _Book(position="6")
    _stop(book, "SL", "2")
    assert _judged(book, claims=ReductionClaims(by_order={"gone": D("5")})) == ["SL"]
    assert _judged(book, claims=ReductionClaims(by_order={"gone": D("4")})) == []


def test_a_plain_order_is_judged_once_by_what_is_left_of_the_claims_of_orders_after_it() -> None:
    """What the gate claims for an order the cache holds counts only once that order is kept,
    so a later take-profit does not take the room of an earlier stop."""
    book = _Book(position="2")
    _stop(book, "SL", "2")
    _target(book, "TP", "2")
    claims = ReductionClaims(by_order={"SL": D("2"), "TP": D("2")})
    assert _judged(book, claims=claims) == ["TP"]


# ---- what covers a position --------------------------------------------------------------------


def _covered(book: _Book) -> bool:
    host = NtTradingNodeHost()
    host._active_nodes["instance"] = SimpleNamespace(cache=book)
    host._without_dust = lambda _instance, _runtime, positions: positions
    return host._positions_protected("instance")


def test_a_stop_resting_for_all_of_the_position_covers_it() -> None:
    book = _Book(position="6")
    _stop(book, "SL", "6", reduce_only=True)
    assert _covered(book) is True


def test_one_stop_is_never_counted_for_two_positions_on_its_instrument() -> None:
    book = _Book(position="6")
    book.hold("6")
    _stop(book, "SL", "6", reduce_only=True)
    with capture_logs() as events:
        assert _covered(book) is False
    assert "nt_position_protection_unjudged" in [e["event"] for e in events]


def test_a_stop_with_an_unanswered_amendment_does_not_cover() -> None:
    book = _Book(position="6")
    stop = _stop(book, "SL", "6", reduce_only=True)
    stop.is_pending_update = True
    assert _covered(book) is False


def test_a_stop_filled_in_part_covers_by_what_is_left() -> None:
    book = _Book(position="4")
    _stop(book, "SL", "6", reduce_only=True, filled="2")
    assert _covered(book) is True
    book.positions[0].quantity = D("5")
    assert _covered(book) is False


# ---- a preserve stop over a cache double ------------------------------------------------------


@pytest.mark.parametrize("declares", [True, False], ids=["declares venue stops", "declares none"])
async def test_only_a_strategy_that_promises_venue_stops_gives_up_its_take_profit(declares) -> None:
    """Six held, no stop, a take-profit for two that fits. A strategy held to its stops
    gives the take-profit up for the stop it still has to place, and the stop fails while
    none comes; one that promises none keeps it, and the stop is confirmed with a warning."""
    book = _Book(position="6")
    _target(book, "TP", "2")
    cancelled: list = []
    strategy = SimpleNamespace(
        rests_exchange_protection=lambda: declares,
        repair_protection=lambda: None,
        cancel_order=lambda order_id, *_a, **_k: cancelled.append(str(order_id)),
    )
    host = NtTradingNodeHost()
    host._shutdown_poll_secs = 0
    host._without_dust = lambda _instance, _runtime, positions: positions
    runtime = SimpleNamespace(cache=book, task=asyncio.get_running_loop().create_future())
    with capture_logs() as events:
        if declares:
            with pytest.raises(EngineStopUnprotected):
                await host._preserve_and_confirm_shutdown(
                    "instance", runtime, (strategy,), timeout_secs=0.05
                )
        else:
            await host._preserve_and_confirm_shutdown(
                "instance", runtime, (strategy,), timeout_secs=0.05
            )
    names = [e["event"] for e in events]
    if declares:
        assert cancelled and set(cancelled) == {"TP"}
        assert "nt_shutdown_preserve_unprotected" in names
    else:
        assert cancelled == []
        assert "nt_shutdown_preserve_protection_unchecked" in names
