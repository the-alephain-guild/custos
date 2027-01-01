"""A stop that is to close every position, while the signed opening gate lets no order out.

Cancels pass a shut gate and orders do not. So before the host withdraws anything that
protects a position it asks whether a close would go out, and if not it withdraws none and
the stop fails. The host, the toolkit strategy, the order gate and its boundary are the real
ones, over a simulated venue; the signed gate is played by one a test opens and shuts. What
the real one answers is in ``tests/test_opening_gate.py``.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from decimal import Decimal
from types import SimpleNamespace

import pytest
from structlog.testing import capture_logs

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode  # noqa: E402
from nautilus_trader.model import OrderSide  # noqa: E402
from nautilus_trader.trading import Strategy  # noqa: E402

from custos.core.engine_protocol import (  # noqa: E402
    EngineFlattenNotAdmitted,
    EngineReadinessChecks,
)
from custos.core.execution_reservation_store import RunnerOpeningGateClosed  # noqa: E402
from custos.engines.nautilus.host import NtTradingNodeHost  # noqa: E402
from custos.engines.nautilus.runner_safety import (  # noqa: E402
    NautilusCachedOrderSemantics,
)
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
from tests.toolkit.test_protective_slots_on_engine import _INSTRUMENT  # noqa: E402

D = Decimal
_STOPS = [(D("6"), D("90.0"))]
_FLATTEN = {"schema_version": 1, "position_policy": "flatten", "confirmation_timeout_secs": 60}


class _Gate:
    """The signed opening gate as far as the boundary asks it."""

    authority = SimpleNamespace(
        deployment_instance_id=DEPLOYMENT_INSTANCE_ID, trading_mode="testnet"
    )

    def __init__(self) -> None:
        self.state = "released"

    @contextmanager
    def control_action(self):
        if self.state == "superseded":  # by a newer signed command, a stop for one
            raise RuntimeError("opening gate differs from current signed authority")
        yield

    def assert_released(self) -> None:
        if self.state != "released":
            raise RunnerOpeningGateClosed("awaiting_opening_release")

    @contextmanager
    def order_dispatch_control(self, verdicts):
        # "superseded" here is a newer command the node may not act under at all: one
        # without a process lease, or for another deployment spec.
        with self.control_action():
            token = verdicts.push("released" if self.state == "released" else "awaiting_release")
            try:
                yield verdicts.current
            finally:
                verdicts.pop(token)

    def defer_refusal(self, _callback) -> bool:
        return False


_REASON = {
    "awaiting release": "awaiting_opening_release",
    "superseded": "execution_control_unavailable",
}
_SHUT = pytest.mark.parametrize("state", _REASON)


@pytest.fixture
def runs(tmp_path, monkeypatch):
    made = _Runs(tmp_path, monkeypatch)
    yield made
    _over(made)


def _gated(runs: _Runs, state: str = "released", *, ready: bool = True) -> _Gate:
    """The run was ready before, as one has to be for its gate to be released."""
    gate = _Gate()
    gate.state = state
    runs.host._active_nodes[runs.instance].seen.ready = ready
    runs.host.boundary.platform_opening_gate = gate
    runs.host._runner_safety_boundaries[runs.instance] = runs.host.boundary
    return gate


def _limit(runs: _Runs, side: OrderSide, price: str, *, reduce_only: bool = False):
    strategy = runs.strategy
    order = strategy.order_factory.limit(
        instrument_id=_INSTRUMENT.id,
        order_side=side,
        quantity=_INSTRUMENT.make_qty(1),
        price=_INSTRUMENT.make_price(D(price)),
        reduce_only=reduce_only,
    )
    strategy.submit_order(order)
    return order.client_order_id


async def _stop_refused(runs: _Runs) -> EngineFlattenNotAdmitted:
    with pytest.raises(EngineFlattenNotAdmitted) as refused:
        await asyncio.wait_for(runs.stop(), timeout=5)
    for _ in range(3):
        await asyncio.sleep(0)
    assert runs.host.attached(runs.instance) and runs.instance not in runs.host._stopping
    return refused.value


def _open(runs: _Runs) -> set:
    return {order.client_order_id for order in runs.venue.cache.orders_open()}


@_SHUT
async def test_no_protective_order_is_withdrawn_while_no_close_would_go_out(runs, state) -> None:
    strategy = await _entered(runs, policy=_FLATTEN)
    resting = runs.resting
    gate = _gated(runs, state)
    with capture_logs() as events:
        refused = await _stop_refused(runs)
    assert (refused.reason_code, refused.protection_withdrawn) == (_REASON[state], False)
    assert refused.position_protected and "stops for all of it rest at the venue" in str(refused)
    assert (runs.held, runs.resting) == ([6.0], resting)
    assert runs.host.refusals == [], "nothing was asked of the gate that it had to refuse"
    (said,) = [e for e in events if e["event"] == "nt_shutdown_flatten_not_admitted"]
    assert (said["log_level"], said["reason_code"]) == ("error", _REASON[state])
    assert (said["protection_withdrawn"], said["position_protected"]) == (False, True)
    assert not runs.host.flatten_unfinished(runs.instance), "the node runs on"
    assert strategy._shutdown_position_policy == "preserve"

    # Once released the stop asked for again closes it.
    gate.state = "released"
    await runs.stop()
    assert (runs.held, runs.resting) == ([], [])


async def test_what_could_add_risk_is_withdrawn_all_the_same(runs) -> None:
    await _entered(runs, policy=_FLATTEN)
    entry = _limit(runs, OrderSide.BUY, "50")
    target = _limit(runs, OrderSide.SELL, "150", reduce_only=True)
    stop = _open(runs) - {entry, target}
    assert len(stop) == 1
    _gated(runs, "awaiting release")
    refused = await _stop_refused(runs)
    assert not refused.protection_withdrawn
    assert _open(runs) == stop | {target}
    assert runs.held == [6.0]


@pytest.mark.parametrize("state", ["awaiting release", "released"])
async def test_a_stop_the_capacity_rule_cannot_prove_is_asked_about_before_it_goes(
    runs, state
) -> None:
    """Judged as one that could add risk -- an amendment of it in flight that the gate did
    not register, say -- a stop still guards the position. It is not withdrawn before the
    gate is asked whether a close would go out; withdrawn, that is said."""
    await _entered(runs, policy=_FLATTEN)
    (stop,) = _open(runs)
    judged = runs.host._risk_increasing_orders
    runs.host._risk_increasing_orders = lambda *args: (
        [order for order in args[2] if order.client_order_id == stop] or judged(*args)
    )
    gate = _gated(runs, state)
    asked: list = []
    cancel = runs.strategy.cancel_order

    def cancels(order_id, *args, **options) -> None:
        asked.append(order_id)
        cancel(order_id, *args, **options)
        gate.state = "awaiting release"

    runs.strategy.cancel_order = cancels
    refused = await _stop_refused(runs)
    if state == "awaiting release":
        assert asked == [] and _open(runs) == {stop}
        assert (refused.protection_withdrawn, refused.position_protected) == (False, True)
    else:
        assert asked == [stop]
        assert refused.protection_withdrawn is True
    assert runs.held == [6.0]


async def test_a_stop_that_cannot_be_judged_is_asked_about_as_one_that_guards(
    runs, monkeypatch
) -> None:
    """Judged as one that could add risk, and whether it guards the position cannot be told:
    it may, so it is not withdrawn while no close would go out."""
    await _entered(runs, policy=_FLATTEN)
    (stop,) = _open(runs)
    judged = runs.host._risk_increasing_orders
    runs.host._risk_increasing_orders = lambda *args: (
        [order for order in args[2] if order.client_order_id == stop] or judged(*args)
    )

    def unjudged(_semantics, _order) -> bool:
        raise RuntimeError("the cache could not be read")

    monkeypatch.setattr(NautilusCachedOrderSemantics, "order_is_protective_stop", unjudged)
    _gated(runs, "awaiting release")
    asked: list = []
    cancel = runs.strategy.cancel_order
    runs.strategy.cancel_order = lambda order_id, *args, **options: (
        asked.append(order_id) or cancel(order_id, *args, **options)
    )
    refused = await _stop_refused(runs)
    assert asked == [] and _open(runs) == {stop}
    assert refused.protection_withdrawn is False
    assert runs.held == [6.0]


@pytest.mark.parametrize("ready", [True, False], ids=["ready", "never ready"])
@pytest.mark.parametrize("adds_risk", [True, False], ids=["entries", "what only reduces"])
async def test_with_nothing_held_a_shut_gate_does_not_keep_the_stop_from_ending(
    runs, adds_risk, ready
) -> None:
    """Orders alone protect nothing, whatever they would do, and cancels pass."""
    await runs.deploy(policy=_FLATTEN)
    _limit(runs, OrderSide.BUY, "50")
    _limit(runs, OrderSide.BUY, "49")
    _gated(runs, "awaiting release", ready=ready)
    if not adds_risk:
        runs.host._risk_increasing_orders = lambda *_args: []
    with capture_logs() as events:
        boundary = await asyncio.wait_for(runs.host.stop_at_boundary(runs.instance), timeout=5)
    assert boundary.stopped_gracefully and _open(runs) == set()
    assert "nt_shutdown_flatten_confirmed" in [event["event"] for event in events]
    assert not runs.host.attached(runs.instance)


@_SHUT
async def test_a_gate_that_shuts_half_way_ends_the_withdrawing(runs, state) -> None:
    """The second protective order stays. What replaces the first is refused by the gate,
    which is said, and comes on a later bar once it opens."""
    strategy = await _entered(runs, policy=_FLATTEN)
    target = _limit(runs, OrderSide.SELL, "150", reduce_only=True)
    (stop,) = _open(runs) - {target}
    gate = _gated(runs)
    cancel, asked = strategy.cancel_order, []

    def shuts_after_the_first(order_id, *args, **options) -> None:
        cancel(order_id, *args, **options)
        asked.append(order_id)
        gate.state = state

    strategy.cancel_order = shuts_after_the_first
    refused = await _stop_refused(runs)
    assert (refused.reason_code, refused.protection_withdrawn) == (_REASON[state], True)
    # Which of the two it was says whether the position is still protected.
    assert refused.position_protected is (asked == [target])
    assert "this stop had withdrawn protective orders" in str(refused)
    assert len(asked) == 1 and _open(runs) == {stop, target} - set(asked)
    assert runs.held == [6.0]


async def test_a_gate_that_shuts_before_the_close_leaves_what_the_contract_says(runs) -> None:
    """Everything is withdrawn by then, and the gate refuses the stop that was to come back.
    The strategy goes on asking on every bar."""
    strategy = await _entered(runs, policy=_FLATTEN)
    gate = _gated(runs)
    cancel = strategy.cancel_order

    def shuts_after(order_id, *args, **options) -> None:
        cancel(order_id, *args, **options)
        gate.state = "awaiting release"

    strategy.cancel_order = shuts_after
    # The cancel is under way and unanswered: the host waits for it before it closes.
    refused = await _stop_refused(runs)
    assert refused.protection_withdrawn and runs.held == [6.0]
    assert runs.resting == []
    assert not refused.position_protected and "no stops for all of it" in str(refused)

    # The stop tried again withdraws nothing. The position is as bare as it was.
    again = await _stop_refused(runs)
    assert not again.protection_withdrawn and not again.position_protected
    assert "no stops for all of it" in str(again)
    assert {r.reason_code for r in runs.host.refusals} == {"awaiting_opening_release"}
    strategy.cancel_order = cancel

    gate.state = "released"
    for _ in range(3):
        await runs.bar()
    assert runs.stops == _STOPS
    await runs.stop()
    assert runs.held == []


async def test_the_first_stop_of_a_process_says_that_the_position_is_bare(runs) -> None:
    """Whatever took the stop away did so before this process: nothing here remembers it."""
    strategy = await _entered(runs, policy=_FLATTEN)
    runs.venue.quiet = True
    (stop,) = _open(runs)
    Strategy.cancel_order(strategy, stop)
    runs.venue.tick()
    assert (runs.held, runs.resting) == ([6.0], [])
    _gated(runs, "awaiting release")
    with capture_logs() as events:
        refused = await _stop_refused(runs)
    assert not refused.protection_withdrawn and not refused.position_protected
    (said,) = [e for e in events if e["event"] == "nt_shutdown_flatten_not_admitted"]
    assert said["position_protected"] is False


async def test_a_position_whose_stops_cannot_be_read_is_not_called_protected(
    runs, monkeypatch
) -> None:
    await _entered(runs, policy=_FLATTEN)
    _gated(runs, "awaiting release")

    def unreadable(*_args) -> bool:
        raise RuntimeError("order leaves quantity is not a decimal")

    monkeypatch.setattr(NautilusCachedOrderSemantics, "position_is_protected", unreadable)
    with capture_logs() as events:
        refused = await _stop_refused(runs)
    assert not refused.position_protected
    assert "nt_position_protection_unjudged" in [e["event"] for e in events]


# ---- a run that was never ready --------------------------------------------------------------


@_SHUT
async def test_a_run_never_ready_is_stopped_with_its_stops_left_where_no_close_goes_out(
    runs, state
) -> None:
    """Its gate would never be released, so the stop would be refused for good and the instance
    could neither be stopped nor started. As when its start fails with a position held."""
    strategy = await _entered(runs, policy=_FLATTEN)
    entry = None
    if state == "awaiting release":  # a superseded gate lets no cancel out either
        entry = _limit(runs, OrderSide.BUY, "50")
    _gated(runs, state, ready=False)
    with capture_logs() as events:
        boundary = await asyncio.wait_for(runs.host.stop_at_boundary(runs.instance), timeout=5)
    assert boundary.node_was_running and boundary.stopped_gracefully
    assert (runs.held, runs.stops) == ([6.0], _STOPS) and entry not in _open(runs)
    assert strategy._shutdown_position_policy == "preserve"
    names = [event["event"] for event in events]
    assert "nt_shutdown_preserve_confirmed" in names
    assert "nt_shutdown_flatten_confirmed" not in names
    (said,) = [e for e in events if e["event"] == "nt_shutdown_flatten_left_as_preserve"]
    assert (said["log_level"], said["reason_code"]) == ("warning", _REASON[state])
    assert runs.host.refusals == []

    await runs.deploy(policy=_FLATTEN)
    await runs.stop()
    assert runs.held == []


async def test_a_flatten_an_earlier_run_left_unfinished_is_still_so_after_that(runs) -> None:
    """The shut gate let this run place no stop either, so it took nothing over."""
    await _entered(runs, policy=_FLATTEN)
    runs.host._unfinished_flattens.add(runs.instance)
    _gated(runs, "awaiting release", ready=False)
    await runs.stop()
    assert runs.host.flatten_unfinished(runs.instance)


async def test_a_run_never_ready_is_flattened_where_the_gate_lets_a_close_out(runs) -> None:
    await _entered(runs, policy=_FLATTEN)
    _gated(runs, "released", ready=False)
    await runs.stop()
    assert (runs.held, runs.resting) == ([], [])


@pytest.mark.parametrize("ask", ["wait_ready", "deployment_ready"])
async def test_a_run_that_was_ready_once_is_not_left_with_its_position_open(runs, ask) -> None:
    """Its gate can be released, or was: the stop fails, and can be asked for again."""
    await _entered(runs, policy=_FLATTEN)
    _gated(runs, "awaiting release", ready=False)
    host, checks = runs.host, runs.host._readiness_checks

    async def ready(*_args) -> EngineReadinessChecks:
        return EngineReadinessChecks.all_ready()

    host._readiness_checks = ready
    if ask == "wait_ready":
        await host.wait_ready(host._lifecycle_authorities[runs.instance], timeout_secs=1)
    else:
        assert await host.deployment_ready(runs.instance)
    host._readiness_checks = checks
    assert (await _stop_refused(runs)).position_protected
    assert (runs.held, runs.stops) == ([6.0], _STOPS)


@pytest.mark.parametrize("mode", [SLTPMode.STRATEGY, SLTPMode.EXCHANGE])
async def test_a_node_that_ends_after_a_refused_flatten_keeps_the_stops(runs, mode) -> None:
    """As when the runner's process is told to end: the host is closed, that stop fails, and
    the loop then cancels the run. In every stop mode."""
    strategy = await _entered(runs, policy=_FLATTEN)
    _gated(runs, "awaiting release")
    strategy._mode = mode
    runtime = runs.host._active_nodes[runs.instance]
    with pytest.raises(EngineFlattenNotAdmitted):
        await asyncio.wait_for(runs.host.close(), timeout=5)
    runtime.task.cancel()
    await asyncio.wait({runtime.task}, timeout=5)
    assert runtime.task.cancelled() and runtime.node.disposed
    assert (runs.held, runs.stops) == ([6.0], _STOPS)


async def test_without_a_signed_gate_nothing_is_asked(runs) -> None:
    await _entered(runs, policy=_FLATTEN)
    boundary = runs.host.boundary
    runs.host._runner_safety_boundaries[runs.instance] = boundary
    asked: list = []
    boundary.close_refusal = lambda: asked.append(True)
    await runs.stop()
    assert (runs.held, asked) == ([], [])


def test_a_strategy_that_cannot_hear_of_a_flatten_given_up_is_told_to_preserve() -> None:
    told: list = []
    strategy = SimpleNamespace(prepare_shutdown=told.append)
    NtTradingNodeHost._give_up_flatten("instance", (strategy,))
    assert told == ["preserve"]
