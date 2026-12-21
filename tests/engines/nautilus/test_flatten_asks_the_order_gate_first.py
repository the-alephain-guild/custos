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

from custos.core.engine_protocol import EngineFlattenNotAdmitted  # noqa: E402
from custos.core.execution_reservation_store import RunnerOpeningGateClosed  # noqa: E402
from custos.engines.nautilus.host import NtTradingNodeHost  # noqa: E402
from tests.engines.nautilus.test_protective_stops_through_the_host import (  # noqa: E402
    _dropped_on_this_thread,  # noqa: F401 - what a module of real strategies needs
    _entered,
    _over,
    _Runs,
)
from tests.engines.nautilus.test_runner_safety_execution_boundary import (  # noqa: E402
    DEPLOYMENT_INSTANCE_ID,
)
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


def _gated(runs: _Runs, state: str = "released") -> _Gate:
    gate = _Gate()
    gate.state = state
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
    assert "no order that protects it was withdrawn" in str(refused)
    assert (runs.held, runs.resting) == ([6.0], resting)
    assert runs.host.refusals == [], "nothing was asked of the gate that it had to refuse"
    (said,) = [e for e in events if e["event"] == "nt_shutdown_flatten_not_admitted"]
    assert (said["log_level"], said["reason_code"]) == ("error", _REASON[state])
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


@pytest.mark.parametrize("adds_risk", [True, False], ids=["entries", "what only reduces"])
async def test_with_nothing_held_a_shut_gate_does_not_keep_the_stop_from_ending(
    runs, adds_risk
) -> None:
    """Orders alone protect nothing, whatever they would do, and cancels pass."""
    await runs.deploy(policy=_FLATTEN)
    _limit(runs, OrderSide.BUY, "50")
    _limit(runs, OrderSide.BUY, "49")
    _gated(runs, "awaiting release")
    if not adds_risk:
        runs.host._risk_increasing_orders = lambda *_args: []
    boundary = await asyncio.wait_for(runs.host.stop_at_boundary(runs.instance), timeout=5)
    assert boundary.stopped_gracefully and _open(runs) == set()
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
    assert "protective orders were withdrawn" in str(refused)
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
    assert {r.reason_code for r in runs.host.refusals} == {"awaiting_opening_release"}
    strategy.cancel_order = cancel

    gate.state = "released"
    for _ in range(3):
        await runs.bar()
    assert runs.stops == _STOPS
    await runs.stop()
    assert runs.held == []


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
