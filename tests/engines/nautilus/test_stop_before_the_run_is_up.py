"""A stop that finds a run which never got as far as Running.

NautilusTrader enters that state once its start-up reconciliation has returned and its trader
has started. Before that the cache holds nothing because nothing was read, not because
nothing is there. So such a stop carries no shutdown policy out and confirms nothing: it ends
the run, releases the node and says that no engine was running. What an earlier run left at
the venue stays as it was, and so does what is known of a flatten that was cut short.

The host, the toolkit strategy and the lifecycle supervisor are the real ones, over a
simulated venue that keeps positions and orders from one run to the next.
"""

from __future__ import annotations

import asyncio

import pytest
from structlog.testing import capture_logs

pytest.importorskip("nautilus_trader")

from nautilus_trader.live import NodeState  # noqa: E402
from nautilus_trader.model import OrderSide  # noqa: E402

from custos.core.engine_lifecycle import EngineStopIncomplete  # noqa: E402
from custos.core.engine_protocol import EngineFlattenUnfinished  # noqa: E402
from tests.engines.nautilus.test_flatten_asks_the_order_gate_first import (  # noqa: E402
    _limit,
    _open,
)
from tests.engines.nautilus.test_protective_stops_through_the_host import (  # noqa: E402
    _dropped_on_this_thread,  # noqa: F401 - what a module of real strategies needs
    _entered,
    _over,
    _Runs,
)
from tests.engines.nautilus.test_stop_when_the_run_ends import (  # noqa: E402
    _STOPS,
    _policy,
    _Watched,
    _while_closing,
)
from tests.fixtures.leverage import account_at_the_signed_leverage  # noqa: E402, F401
from tests.test_engine_lifecycle import (  # noqa: E402
    _StopBoundaryStore,
    _supervisor,
    _verified,
)


@pytest.fixture
def runs(tmp_path, monkeypatch):
    made = _Runs(tmp_path, monkeypatch)
    yield made
    _over(made)


_POLICY = pytest.mark.parametrize("position_policy", ["preserve", "flatten"])
_LEASED = pytest.mark.parametrize("leased", [False, True], ids=["no lease", "a lease"])
_HOW = pytest.mark.parametrize("how", ["connecting", "the start fails meanwhile"])


async def _connecting(runs: _Runs, position_policy: str, *, leased: bool = False) -> _Watched:
    """The next run of the instance, which gets no further than that."""
    runs.venue.connecting = True
    await runs.deploy(policy=_policy(position_policy))
    watched = _Watched(runs, leased=leased)
    assert watched.runtime.handle.state == NodeState.STARTING
    return watched


def _fails_meanwhile(watched: _Watched) -> None:
    """The start fails while the stop signs something, before it comes to the node."""
    sign, left = watched.host._sign_toolkit_difference_within_stop, [True]

    async def fails(instance: str) -> None:
        if left:
            left.clear()
            await watched.end("failed")
        await sign(instance)

    watched.host._sign_toolkit_difference_within_stop = fails


async def _left_by_a_dead_run(runs: _Runs) -> set:
    """Six held, their stop and an entry, from a process that ended with nothing cleaned up."""
    strategy = await _entered(runs, policy=_policy("preserve"))
    _limit(runs, OrderSide.BUY, "50")
    strategy.on_stop = lambda: None
    watched = _Watched(runs, leased=False)
    await watched.end("cancelled")
    return _open(runs)


async def _cut_short(runs: _Runs) -> None:
    """A flatten whose node ended after the stops were withdrawn and before the close."""
    await _entered(runs, policy=_policy("flatten"))
    watched = _Watched(runs, leased=False)
    closes = runs.host.flatten_positions
    await _while_closing(watched, "over")
    with pytest.raises(EngineFlattenUnfinished):
        await watched.stop()
    runs.host.flatten_positions = closes
    assert (runs.held, runs.stops) == ([6.0], [])


@_LEASED
@_HOW
@_POLICY
async def test_nothing_is_confirmed_and_the_node_is_released(
    runs, position_policy, how, leased
) -> None:
    left = await _left_by_a_dead_run(runs)
    watched = await _connecting(runs, position_policy, leased=leased)
    if how != "connecting":
        _fails_meanwhile(watched)
    with capture_logs() as events:
        boundary = await watched.stop()
    watched.assert_released()
    assert not boundary.node_was_running and boundary.reaped
    assert boundary.stop_causes() == {"engine_not_running_at_stop"}
    assert (boundary.valuation, boundary.valuation_failure, watched.read) == (None, None, [])
    assert not [e for e in events if e["event"].endswith("_confirmed")]
    (said,) = [e for e in events if e["event"] == "nt_shutdown_policy_not_carried_out"]
    assert (said["log_level"], said["position_policy"]) == ("warning", position_policy)
    assert not runs.strategy._started
    assert runs.strategy._shutdown_position_policy == "preserve"
    assert (runs.held, _open(runs)) == ([6.0], left)
    # What is left at the venue is not known, which is not the same as nothing.
    assert runs.host.stop_residue(runs.instance) is None
    assert runs.host.stop_dust(runs.instance) is None

    # The instance runs again, and stops as its policy says.
    runs.venue.connecting = False
    await runs.deploy(policy=_policy(position_policy))
    again = await runs.host.stop_at_boundary(runs.instance)
    assert again.node_was_running and again.stopped_gracefully
    assert runs.held == ([6.0] if position_policy == "preserve" else [])
    assert runs.host.stop_residue(runs.instance) == {}


@_HOW
@_POLICY
async def test_a_flatten_cut_short_is_not_forgotten_by_it(runs, position_policy, how) -> None:
    """The run took nothing over. Only one that came up guards what was left, or closes it."""
    await _cut_short(runs)
    watched = await _connecting(runs, position_policy)
    if how != "connecting":
        _fails_meanwhile(watched)
    boundary = await watched.stop()
    assert not boundary.stopped_gracefully
    assert runs.host.flatten_unfinished(runs.instance)
    assert (runs.held, runs.stops) == ([6.0], [])

    runs.venue.connecting = False
    await runs.deploy(policy=_policy(position_policy))
    assert runs.stops == _STOPS
    await runs.stop()
    assert not runs.host.flatten_unfinished(runs.instance)


class _HostEngine:
    """The host behind the lifecycle supervisor, as far as a stop goes."""

    def __init__(self, runs: _Runs) -> None:
        self._runs = runs

    def supports_trading_mode(self, _mode: str) -> bool:
        return True

    async def stop_at_boundary(self, _instance: str):
        return await self._runs.host.stop_at_boundary(self._runs.instance)

    def flatten_unfinished(self, _instance: str) -> bool:
        return self._runs.host.flatten_unfinished(self._runs.instance)


async def _signed_stop(runs: _Runs) -> list[dict]:
    store = _StopBoundaryStore()
    await _supervisor(store, _HostEngine(runs)).apply_non_running(
        delivery_id="stop", verified=_verified(generation=2, lifecycle_state="stopped")
    )
    return store.stop_commits


@_POLICY
async def test_a_signed_stop_of_it_is_applied_without_a_valuation(runs, position_policy) -> None:
    """As one that finds no node at all: the instance can always be stopped, and the record
    says that no engine was running then."""
    await _left_by_a_dead_run(runs)
    await _connecting(runs, position_policy)
    (commit,) = await _signed_stop(runs)
    assert commit["causes"] == {"engine_not_running_at_stop"}
    assert commit["boundary"].valuation is None


async def test_a_signed_stop_after_it_still_finds_the_flatten_unfinished(runs) -> None:
    await _cut_short(runs)
    watched = await _connecting(runs, "flatten")
    await watched.stop()
    with pytest.raises(EngineStopIncomplete) as refused:
        await _signed_stop(runs)
    assert refused.value.reason_code == "flatten_unfinished"


@_POLICY
async def test_a_run_that_comes_up_during_the_stop_is_stopped_as_its_policy_says(
    runs, position_policy
) -> None:
    left = await _left_by_a_dead_run(runs)
    watched = await _connecting(runs, position_policy)
    sign = runs.host._sign_toolkit_difference_within_stop

    async def comes_up(instance: str) -> None:
        runs.venue.connecting = False
        while watched.runtime.handle.state != NodeState.RUNNING and not watched.task.done():
            await asyncio.sleep(0)
        await sign(instance)

    runs.host._sign_toolkit_difference_within_stop = comes_up
    boundary = await watched.stop()
    assert boundary.node_was_running and watched.read == [(True, True)]
    if position_policy == "flatten":
        assert (runs.held, runs.resting) == ([], [])
    else:
        assert (runs.held, runs.stops) == ([6.0], _STOPS) and _open(runs) < left


async def test_a_run_seen_up_is_not_taken_for_one_that_never_was(runs) -> None:
    """It is ending by itself when the stop comes, and says no longer that it runs."""
    await _entered(runs, policy=_policy("flatten"))
    watched = _Watched(runs, leased=False)
    assert (await runs.host.check_engine_connected(runs.instance)).exec_connected
    watched.runtime.handle.state = NodeState.SHUTTING_DOWN
    boundary = await watched.stop()
    assert boundary.node_was_running and runs.held == []
