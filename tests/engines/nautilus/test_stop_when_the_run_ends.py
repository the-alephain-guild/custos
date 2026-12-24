"""A node whose run ends while a stop of it is under way, or without any stop.

For every step of a stop, however the run ends there (it is over, failed or was cancelled)
and whether the host holds a platform lease for the account or not: the node is disposed of
once, the account is read before that or not at all, and the lease, the account and the lock
of the checkpoint directory are let go. A flatten that was not confirmed by then is said to be
unfinished, by this stop and by the ones after it.

The host, the toolkit strategy and the order gate are the real ones; the venue is a simulated
one that keeps positions and orders from one run to the next.
"""

from __future__ import annotations

import asyncio
import gc
from decimal import Decimal
from types import SimpleNamespace

import pytest
from structlog.testing import capture_logs

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter.protective_checkpoint import CheckpointLock  # noqa: E402

from custos.core.engine_protocol import (  # noqa: E402
    EngineFlattenUnfinished,
    EngineReadinessChecks,
)
from custos.engines.nautilus import host as nautilus_host  # noqa: E402
from custos.engines.nautilus.host import NtTradingNodeHost  # noqa: E402
from tests.engines.nautilus.test_protective_stops_through_the_host import (  # noqa: E402
    _dropped_on_this_thread,  # noqa: F401 - what a module of real strategies needs
    _entered,
    _over,
    _Runs,
)
from tests.fixtures.fake_live_node import FakeLiveNodeType  # noqa: E402
from tests.fixtures.leverage import account_at_the_signed_leverage  # noqa: E402, F401
from tests.test_nt_trading_node_host import _Artifact, _credential, _spec  # noqa: E402
from tests.test_stop_is_single_flight import _deployed as _deployed_unanswered  # noqa: E402

D = Decimal
_STOPS = [(D("6"), D("90.0"))]


def _policy(position_policy: str) -> dict:
    """One that waits far longer than any of these tests may take."""
    return {
        "schema_version": 1,
        "position_policy": position_policy,
        "confirmation_timeout_secs": 60,
    }


@pytest.fixture
def runs(tmp_path, monkeypatch):
    made = _Runs(tmp_path, monkeypatch)
    yield made
    _over(made)


class _Lease:
    def __init__(self) -> None:
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


class _Watched:
    """One run of a deployment, and what the host did about it."""

    def __init__(self, runs: _Runs, *, leased: bool) -> None:
        self.runs, self.host, self.instance = runs, runs.host, runs.instance
        self.runtime = self.host._active_nodes[self.instance]
        self.node, self.task = self.runtime.node, self.runtime.task
        self.lease = _Lease() if leased else None
        if leased:
            self.host._platform_process_leases[self.instance] = self.lease
        # Whether the run was over and the node there, each time the account was read.
        self.read: list[tuple[bool, bool]] = []
        value = self.host._value_stop_boundary

        def reads(*args):
            self.read.append((self.task.done(), self.node.disposals == 0))
            return value(*args)

        self.host._value_stop_boundary = reads
        self.covered: list = []
        strategy = runs.strategy
        cover = getattr(strategy, "shutdown_incomplete", lambda: None)
        strategy.shutdown_incomplete = lambda: (self.covered.append(True), cover())

    def ask_to_end(self, how: str) -> None:
        if how == "over":
            type(self.runtime.handle).stop(self.runtime.handle)
        elif how == "failed":
            self.runs.venue.run_error = RuntimeError("the event loop of the node died")
        else:
            self.task.cancel()

    async def end(self, how: str) -> None:
        self.ask_to_end(how)
        await asyncio.wait({self.task}, timeout=5)
        assert self.task.done()

    async def stop(self):
        return await asyncio.wait_for(self.host.stop_at_boundary(self.instance), timeout=5)

    def assert_kept(self) -> None:
        """The run goes on and the node is there for another stop."""
        host = self.host
        assert host.attached(self.instance) and self.node.disposals == 0
        assert self.instance not in host._stopping
        assert self.lease is None or self.lease.closed == 0

    def assert_released(self) -> None:
        host = self.host
        assert self.node.disposals == 1
        assert self.lease is None or self.lease.closed == 1
        for registry in (
            host._active_nodes,
            host._stopping,
            host._pending_reaps,
            host._platform_process_leases,
            host._execution_account_partitions,
            host._shutdown_policies,
        ):
            assert self.instance not in registry
        CheckpointLock.acquire(self.runs.directory).release()


_HOW = pytest.mark.parametrize("how", ["over", "failed", "cancelled"])
_LEASED = pytest.mark.parametrize("leased", [False, True], ids=["no lease", "a lease"])


async def _while_signing(watched: _Watched, how: str) -> None:
    """The run ends in the first thing a stop waits for."""
    sign, left = watched.host._sign_toolkit_difference_within_stop, [True]

    async def ends_meanwhile(instance: str) -> None:
        if left:
            left.clear()
            await watched.end(how)
        await sign(instance)

    watched.host._sign_toolkit_difference_within_stop = ends_meanwhile


async def _while_closing(watched: _Watched, how: str) -> None:
    """The run ends once the protective stops are withdrawn, before the close is sent."""

    async def ends_instead(*_args) -> None:
        assert watched.runs.resting == [], "the stops are withdrawn by now"
        await watched.end(how)

    watched.host.flatten_positions = ends_instead


def _events(events: list) -> list[str]:
    return [event["event"] for event in events]


# ---- a flatten -----------------------------------------------------------------------------


@_LEASED
@_HOW
@pytest.mark.parametrize("arrange", [_while_signing, _while_closing], ids=["signing", "closing"])
async def test_a_flatten_cut_short_by_the_end_of_the_run_is_said_to_be_unfinished(
    runs, arrange, how, leased
) -> None:
    await _entered(runs, policy=_policy("flatten"))
    watched = _Watched(runs, leased=leased)
    await arrange(watched, how)
    with capture_logs() as events, pytest.raises(EngineFlattenUnfinished, match="may be open"):
        await watched.stop()
    watched.assert_released()
    assert (watched.read, watched.covered) == ([], [])
    assert runs.held == [6.0]
    # Told of no flatten by then, the strategy kept what protects its position.
    assert runs.stops == (_STOPS if arrange is _while_signing else [])
    (said,) = [e for e in events if e["event"] == "nt_shutdown_flatten_cut_short"]
    assert said["log_level"] == "error" and said["position_may_be_open_and_unprotected"]
    assert "nt_stop_completed" not in _events(events)

    # A stop asked for again has nothing to close it with, and says so.
    with capture_logs() as events:
        again = await watched.stop()
    assert not again.node_was_running and not again.stopped_gracefully
    assert "nt_stop_flatten_still_unfinished" in _events(events)
    assert runs.host.flatten_unfinished(runs.instance)
    assert runs.host.stop_residue(runs.instance) is None, "what is left is not known"


async def test_the_next_run_guards_what_a_cut_short_flatten_left_and_can_close_it(runs) -> None:
    await _entered(runs, policy=_policy("flatten"))
    watched = _Watched(runs, leased=False)
    closes = runs.host.flatten_positions
    await _while_closing(watched, "over")
    with pytest.raises(EngineFlattenUnfinished):
        await watched.stop()
    runs.host.flatten_positions = closes

    await runs.deploy(policy=_policy("flatten"))
    assert (runs.held, runs.stops) == ([6.0], _STOPS)
    await runs.stop()
    assert (runs.held, runs.resting) == ([], [])
    assert not runs.host.flatten_unfinished(runs.instance)
    boundary = await runs.host.stop_at_boundary(runs.instance)
    assert boundary.stopped_gracefully and not boundary.node_was_running


async def test_a_later_run_that_came_up_ends_what_is_said_of_the_flatten(runs) -> None:
    """Its start judged and guarded what was there. It may end by itself after that."""
    host = runs.host
    await _entered(runs, policy=_policy("flatten"))
    host._unfinished_flattens.add(runs.instance)

    async def ready(*_args) -> EngineReadinessChecks:
        return EngineReadinessChecks.all_ready()

    host._readiness_checks = ready
    await host.wait_ready(host._lifecycle_authorities[runs.instance], timeout_secs=1)
    assert not host.flatten_unfinished(runs.instance)
    await runs.stop()


@_LEASED
@_HOW
async def test_with_nothing_held_a_flatten_is_finished_when_the_run_ends(runs, how, leased) -> None:
    await runs.deploy(policy=_policy("flatten"))
    watched = _Watched(runs, leased=leased)
    await _while_signing(watched, how)
    _assert_stopped(watched, await watched.stop(), how)
    assert not runs.host.flatten_unfinished(runs.instance)


@pytest.mark.parametrize("held", [False, True])
@_HOW
async def test_a_run_that_ends_in_the_last_wait_is_judged_by_what_it_left(runs, how, held) -> None:
    """The time is up when the host looks again. Nothing left is flat, whenever it is seen."""
    if held:
        await _entered(runs, policy=_policy("flatten"))
    else:
        await runs.deploy(policy=_policy("flatten"))
    watched = _Watched(runs, leased=False)
    runs.host._shutdown_policies[runs.instance] = nautilus_host._ShutdownPolicy("flatten", 0.02)
    runs.host._shutdown_poll_secs = 0.1
    stopping = asyncio.create_task(watched.stop())
    await asyncio.sleep(0.01)  # it looked once, and waits past its time
    watched.ask_to_end(how)
    with capture_logs() as events:
        if held:
            with pytest.raises(EngineFlattenUnfinished):
                await stopping
        else:
            _assert_stopped(watched, await stopping, how)
    watched.assert_released()
    assert ("nt_shutdown_flatten_confirmed" in _events(events)) is not held
    assert ("nt_shutdown_flatten_unconfirmed" in _events(events)) is held
    assert runs.host.flatten_unfinished(runs.instance) is held


async def test_a_run_that_goes_on_is_not_flat_for_having_been_seen_so_once(runs) -> None:
    """An order may still be on its way back to it: only a run that is over has said all."""
    await runs.deploy(policy=_policy("flatten"))
    watched = _Watched(runs, leased=False)
    runs.host._shutdown_policies[runs.instance] = nautilus_host._ShutdownPolicy("flatten", 0.02)
    runs.host._shutdown_poll_secs = 0.1
    with pytest.raises(RuntimeError, match="flatten confirmation timed out"):
        await watched.stop()
    watched.assert_kept()


async def test_a_run_whose_end_cannot_be_read_leaves_the_flatten_unfinished(runs) -> None:
    await runs.deploy(policy=_policy("flatten"))
    watched = _Watched(runs, leased=False)
    await _while_signing(watched, "over")

    def unreadable(_runtime):
        raise RuntimeError("shutdown venue state could not be confirmed")

    runs.host._open_venue_state = unreadable
    with pytest.raises(EngineFlattenUnfinished):
        await watched.stop()
    watched.assert_released()


@pytest.mark.parametrize("held", [False, True])
async def test_a_stop_cancelled_as_the_run_ends_is_unfinished_only_if_something_is_left(
    runs, held
) -> None:
    await (_entered if held else _Runs.deploy)(runs, policy=_policy("flatten"))
    watched = _Watched(runs, leased=False)
    runs.host._shutdown_poll_secs = 60
    stopping = asyncio.create_task(runs.host.stop(runs.instance))
    await asyncio.sleep(0.01)
    await watched.end("over")
    (in_flight,) = runs.host._stops_in_flight.values()
    in_flight.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping
    watched.assert_released()
    assert runs.host.flatten_unfinished(runs.instance) is held


async def test_a_close_that_went_out_before_its_answer_failed_leaves_nothing(runs) -> None:
    """The run ended with it, and the cache has the position closed by then: also one that an
    earlier run had left."""
    await _entered(runs, policy=_policy("flatten"))
    runs.host._unfinished_flattens.add(runs.instance)
    watched = _Watched(runs, leased=False)
    closes = runs.host.flatten_positions

    async def closes_and_fails(*args) -> None:
        await closes(*args)
        await watched.end("over")
        raise ConnectionError("the engine went away")

    runs.host.flatten_positions = closes_and_fails
    _assert_stopped(watched, await watched.stop(), "over")
    assert runs.held == [] and not runs.host.flatten_unfinished(runs.instance)


async def test_a_close_that_failed_with_the_run_settles_an_earlier_preserve_left_uncovered(
    runs,
) -> None:
    """A preserve of this run saw no cover in time and the run went on. A flatten closes
    everything and fails as the run ends: nothing is held that could lack a stop."""
    host = runs.host
    await _entered(runs, policy=_policy("flatten"))
    host._uncovered_preserves.add(runs.instance)
    watched = _Watched(runs, leased=False)
    closes = host.flatten_positions

    async def closes_and_fails(*args) -> None:
        await closes(*args)
        await watched.end("over")
        raise ConnectionError("the engine went away")

    host.flatten_positions = closes_and_fails
    _assert_stopped(watched, await watched.stop(), "over")
    assert runs.held == [] and not host.preserve_unprotected(runs.instance)
    again = await watched.stop()
    assert again.stopped_gracefully and not again.node_was_running


async def test_an_order_nobody_answered_leaves_a_flatten_unfinished(runs) -> None:
    """Sent when the run ended: it may have opened a position since."""
    await runs.deploy(policy=_policy("flatten"))
    watched = _Watched(runs, leased=False)
    await _while_signing(watched, "over")
    state = runs.host._open_venue_state
    sent = SimpleNamespace(client_order_id="sent", instrument_id="BTCUSDT-PERP.BINANCE")

    def with_one_more(runtime):
        positions, orders = state(runtime)
        return positions, [*orders, sent]

    runs.host._open_venue_state = with_one_more
    with pytest.raises(EngineFlattenUnfinished):
        await watched.stop()
    watched.assert_released()


async def test_a_close_that_fails_with_the_run_is_the_cause_of_what_is_said(runs) -> None:
    await _entered(runs, policy=_policy("flatten"))
    watched = _Watched(runs, leased=False)

    async def fails(*_args) -> None:
        await watched.end("failed")
        raise ConnectionError("the engine went away")

    runs.host.flatten_positions = fails
    with pytest.raises(EngineFlattenUnfinished) as said:
        await watched.stop()
    assert isinstance(said.value.__cause__, ConnectionError)
    watched.assert_released()


async def test_containment_does_not_wait_for_a_run_that_is_over(runs) -> None:
    strategy = await _entered(runs)
    watched = _Watched(runs, leased=True)  # the node stays registered until it is released
    runs.host._containment_confirm_secs = 60
    strategy.close_all_positions_with_fallback = lambda _instrument: 1

    async def ends() -> None:
        await asyncio.sleep(0.05)
        runs.host._stopping.add(runs.instance)
        await watched.end("over")

    ending = asyncio.create_task(ends())
    with capture_logs() as events:
        await asyncio.wait_for(
            runs.host.flatten_positions(runs.instance, "drawdown_breach"), timeout=5
        )
    await ending
    assert "nt_containment_not_confirmed" in _events(events)
    runs.host._stopping.discard(runs.instance)
    await watched.stop()
    watched.assert_released()


# ---- a preserving stop, and the end every stop asks for --------------------------------------


def _assert_stopped(watched: _Watched, boundary, how: str) -> None:
    """The node was running and is gone, and its account was read if the run ended well."""
    watched.assert_released()
    assert boundary.node_was_running and boundary.reaped and boundary.stopped_gracefully
    assert boundary.run_task_failed is (how != "over")
    assert watched.read == ([(True, True)] if how == "over" else [])
    assert (boundary.valuation_failure is None and boundary.valuation is None) is (how != "over")


@_LEASED
@_HOW
async def test_a_preserving_stop_whose_run_ends_early_keeps_the_stops(runs, how, leased) -> None:
    await _entered(runs, policy=_policy("preserve"))
    watched = _Watched(runs, leased=leased)
    await _while_signing(watched, how)
    _assert_stopped(watched, await watched.stop(), how)
    assert (runs.held, runs.stops) == ([6.0], _STOPS)


@_LEASED
@_HOW
async def test_a_run_that_ends_when_it_is_asked_to_is_released_once(runs, how, leased) -> None:
    await _entered(runs, policy=_policy("preserve"))
    watched = _Watched(runs, leased=leased)
    watched.runtime.handle.stop = lambda: watched.ask_to_end(how)
    _assert_stopped(watched, await watched.stop(), how)
    assert (runs.held, runs.stops) == ([6.0], _STOPS)


async def test_a_preserving_stop_does_not_wait_for_a_run_that_is_over(monkeypatch) -> None:
    """What could add risk still rests at the venue, and nothing is left to withdraw it."""
    monkeypatch.setattr(nautilus_host, "LiveNode", FakeLiveNodeType)
    host = NtTradingNodeHost()
    host._shutdown_poll_secs = 0.005
    strategy, instance = await _deployed_unanswered(host, "preserve-run-over", timeout_secs=60)
    strategy.cancel_order = lambda _order: strategy.node.request_stop()
    with pytest.raises(RuntimeError, match="run ended with risk-increasing orders"):
        await asyncio.wait_for(host.stop(instance), timeout=5)
    assert strategy.node.disposed and instance not in host._stopping
    assert not host.attached(instance)


# ---- a run that ends without a stop ----------------------------------------------------------


@_LEASED
@_HOW
@pytest.mark.parametrize("position_policy", ["preserve", "flatten"])
@pytest.mark.parametrize("seen", [True, False], ids=["seen by the host", "not seen yet"])
async def test_a_run_nobody_stopped_keeps_its_stops_and_is_released(
    runs, seen, position_policy, how, leased
) -> None:
    """The policy is for a stop, and none was asked for. One asked for after that finds
    nothing running, also if it comes before the host has seen to the node."""
    await _entered(runs, policy=_policy(position_policy))
    watched = _Watched(runs, leased=leased)
    if not seen:
        runs.host._on_node_task_done = lambda *_args: None
    await watched.end(how)
    if seen:
        watched.assert_released()
    assert (runs.held, runs.stops) == ([6.0], _STOPS)
    boundary = await watched.stop()
    watched.assert_released()
    assert not boundary.node_was_running and watched.read == []
    if not seen:
        del runs.host._on_node_task_done

    second = await runs.deploy()
    assert second.block_reasons == frozenset() and runs.stops == _STOPS
    await runs.stop()


# ---- a stop that fails or is cancelled itself ------------------------------------------------


async def _cancel_the_stop(watched: _Watched, at: asyncio.Event) -> None:
    stopping = asyncio.create_task(watched.host.stop(watched.instance))
    await asyncio.wait_for(at.wait(), timeout=5)
    (in_flight,) = watched.host._stops_in_flight.values()
    in_flight.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping


@_LEASED
@pytest.mark.parametrize("where", ["_sign_toolkit_difference_within_stop", "flatten_positions"])
async def test_a_stop_cancelled_while_the_run_goes_on_leaves_the_node(runs, where, leased) -> None:
    await _entered(runs, policy=_policy("flatten"))
    watched = _Watched(runs, leased=leased)
    waiting = asyncio.Event()
    waits = getattr(runs.host, where)

    async def hangs(*_args) -> None:
        waiting.set()
        await asyncio.Event().wait()

    setattr(runs.host, where, hangs)
    await _cancel_the_stop(watched, waiting)
    watched.assert_kept()
    for _ in range(3):
        await asyncio.sleep(0)
    assert (runs.held, runs.stops) == ([6.0], _STOPS)
    assert not runs.host.flatten_unfinished(runs.instance)
    setattr(runs.host, where, waits)
    await watched.stop()
    watched.assert_released()
    assert runs.held == []


@_LEASED
async def test_a_stop_cancelled_while_the_run_ends_releases_it_once(runs, leased) -> None:
    await _entered(runs, policy=_policy("preserve"))
    watched = _Watched(runs, leased=leased)
    asked = asyncio.Event()
    watched.runtime.handle.stop = asked.set  # and the run does not end for it
    await _cancel_the_stop(watched, asked)
    assert watched.task.cancelled()
    watched.assert_released()


async def test_a_cancelled_stop_leaves_a_run_that_outlasts_it_to_a_reap(monkeypatch) -> None:
    monkeypatch.setattr(nautilus_host, "LiveNode", FakeLiveNodeType)
    host = NtTradingNodeHost()
    host._reap_timeout_secs = 0.02
    spec = _spec("cancelled-stop-outlasted")
    instance = spec["deployment_instance_id"]
    await host.deploy(spec, _credential(), _Artifact())
    node = host._active_nodes[instance].node
    node.stop_hangs = node.cancel_hangs = True
    stopping = asyncio.create_task(host.stop(instance))
    while not node.handle().stop_requests:
        await asyncio.sleep(0)
    (in_flight,) = host._stops_in_flight.values()
    in_flight.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping
    try:
        assert not node.disposed
        boundary = await host.stop_at_boundary(instance)
        assert not boundary.reaped and boundary.reap is host._pending_reaps[instance]
        with pytest.raises(RuntimeError, match="already deployed"):
            await host.deploy(spec, _credential(), _Artifact())
    finally:
        node.released.set()
    await boundary.reap
    assert node.disposed
    for registry in (host._stopping, host._active_nodes, host._pending_reaps):
        assert instance not in registry
    gc.collect()


async def _outlasting(monkeypatch, *, leased: bool = False):
    """A host whose node ends for neither its stop nor its cancellation, until it is let."""
    monkeypatch.setattr(nautilus_host, "LiveNode", FakeLiveNodeType)
    host = NtTradingNodeHost()
    host._stop_timeout_secs = host._reap_timeout_secs = 0.02
    spec = _spec("outlasts-its-stop")
    await host.deploy(spec, _credential(), _Artifact())
    instance = spec["deployment_instance_id"]
    node = host._active_nodes[instance].node
    node.stop_hangs = node.cancel_hangs = True
    if leased:
        host._platform_process_leases[instance] = _Lease()
    return host, spec, instance, node


async def _runs_again(host: NtTradingNodeHost, spec: dict, instance: str) -> None:
    for registry in (host._stopping, host._active_nodes, host._pending_reaps):
        assert instance not in registry
    await host.deploy(spec, _credential(), _Artifact())
    await host.stop(instance)
    gc.collect()


@_LEASED
@pytest.mark.parametrize("waits", ["stop", "close"])
async def test_who_waits_for_a_node_to_end_may_go_and_it_is_released(
    monkeypatch, waits, leased
) -> None:
    """The wait is over at once, and the reap goes on."""
    host, spec, instance, node = await _outlasting(monkeypatch, leased=leased)
    waiting = asyncio.create_task(host.close() if waits == "close" else host.stop(instance))
    while instance not in host._pending_reaps:
        await asyncio.sleep(0.001)
    for _ in range(5):
        await asyncio.sleep(0)  # the stop has answered, and the reap is waited for
    assert instance not in host._stops_in_flight and not waiting.done()
    waiting.cancel()
    await asyncio.wait({waiting}, timeout=0.1)
    try:
        assert waiting.cancelled() and not node.disposed
        reap = host._pending_reaps[instance]
    finally:
        node.released.set()
    await asyncio.wait_for(reap, timeout=2)
    assert node.disposed
    await _runs_again(host, spec, instance)


@_LEASED
@pytest.mark.parametrize("when", ["while the run goes on", "once it is over"])
async def test_a_reap_that_is_cancelled_itself_leaves_nobody_waiting(
    monkeypatch, when, leased
) -> None:
    """The node is then released as that of a run nobody stopped."""
    host, spec, instance, node = await _outlasting(monkeypatch, leased=leased)
    boundary = await host.stop_at_boundary(instance)
    signing = asyncio.Event()

    async def signs(_instance: str) -> None:
        signing.set()
        await asyncio.Event().wait()

    if when == "once it is over":
        host._sign_toolkit_difference_within_stop = signs
        node.released.set()
        await asyncio.wait_for(signing.wait(), timeout=2)
        del host._sign_toolkit_difference_within_stop
    boundary.reap.cancel()
    with pytest.raises(asyncio.CancelledError):
        await boundary.reap
    node.released.set()
    for _ in range(5):
        await asyncio.sleep(0)
    assert node.disposed
    await _runs_again(host, spec, instance)


async def test_a_run_that_fails_at_last_is_reaped_as_any_other(monkeypatch) -> None:
    host, spec, instance, node = await _outlasting(monkeypatch)
    waits = node.released.wait

    async def fails() -> None:
        await waits()
        raise RuntimeError("the event loop of the node died")

    node.released.wait = fails
    boundary = await host.stop_at_boundary(instance)
    node.released.set()
    assert await asyncio.wait_for(boundary.reap, timeout=2) > boundary.stop_requested_at
    assert node.disposed
    await _runs_again(host, spec, instance)


async def test_a_mark_left_with_no_node_does_not_keep_an_instance_from_running(monkeypatch) -> None:
    monkeypatch.setattr(nautilus_host, "LiveNode", FakeLiveNodeType)
    host, spec = NtTradingNodeHost(), _spec("a-mark-left")
    instance = spec["deployment_instance_id"]
    host._stopping.add(instance)
    with pytest.raises(RuntimeError, match="still being stopped"):
        await host.deploy(spec, _credential(), _Artifact())
    await host.stop(instance)
    await _runs_again(host, spec, instance)


@_LEASED
@pytest.mark.parametrize("what", ["_value_stop_boundary", "_position_dust_rows"])
async def test_a_stop_that_fails_after_the_run_still_releases_the_node(runs, what, leased) -> None:
    await _entered(runs, policy=_policy("preserve"))
    watched = _Watched(runs, leased=leased)
    how = "over" if what == "_value_stop_boundary" else "failed"
    watched.runtime.handle.stop = lambda: watched.ask_to_end(how)

    def fails(*_args) -> None:
        raise ArithmeticError("the account could not be read")

    setattr(runs.host, what, fails)
    with pytest.raises(ArithmeticError):
        await watched.stop()
    watched.assert_released()


async def test_a_leased_account_is_held_until_its_node_is_disposed_of(runs) -> None:
    """Nothing says that the node let go of it. The next stop tries again."""
    await _entered(runs, policy=_policy("flatten"))
    watched = _Watched(runs, leased=True)
    await _while_closing(watched, "over")
    disposes = watched.node.dispose

    def fails() -> None:
        raise OSError("the kernel is busy")

    watched.node.dispose = fails
    with pytest.raises(EngineFlattenUnfinished):
        await watched.stop()
    with pytest.raises(RuntimeError, match="ownership remains held"):
        await watched.stop()
    assert watched.lease.closed == 0 and runs.instance in runs.host._active_nodes
    assert runs.instance not in runs.host._stopping

    watched.node.dispose = disposes
    assert not (await watched.stop()).stopped_gracefully
    watched.assert_released()


async def test_a_papertrade_exit_that_is_not_proved_keeps_its_account(runs) -> None:
    """The platform's Papertrade stops by its own path. Its lease is kept for the next stop,
    also when the run is over: nothing shows that the account holds nothing."""

    class _NotFlat:
        execution_released = True

        def require_flat_stop(self, *, cache) -> None:
            raise RuntimeError("a nonflat node requires its signed stop")

        def close(self) -> None:
            closed.append(True)

    closed: list = []
    await _entered(runs)
    watched = _Watched(runs, leased=True)
    runs.host._papertrade_runtimes[runs.instance] = _NotFlat()
    await _while_signing(watched, "over")
    with pytest.raises(RuntimeError, match="requires its signed stop"):
        await watched.stop()
    assert (closed, watched.node.disposals, watched.lease.closed) == ([], 0, 0)
    assert runs.instance in runs.host._active_nodes
    assert runs.instance not in runs.host._stopping
    del runs.host._papertrade_runtimes[runs.instance]
    await watched.stop()
    watched.assert_released()


async def test_an_instance_is_not_deployed_again_while_its_stop_has_the_node(runs) -> None:
    """The run is over and dropped by then, and what the stop releases is the instance's."""
    await _entered(runs, policy=_policy("preserve"))
    watched = _Watched(runs, leased=False)
    refused: list = []
    value = runs.host._value_stop_boundary

    def deploys_meanwhile(*args):
        assert runs.instance not in runs.host._active_nodes
        refused.append(asyncio.ensure_future(runs.deploy()))
        return value(*args)

    async def lets_it(instance: str) -> None:
        if refused:
            await asyncio.wait(refused)

    runs.host._sign_toolkit_difference_within_stop = lets_it
    runs.host._value_stop_boundary = deploys_meanwhile
    await watched.stop()
    with pytest.raises(RuntimeError, match="still being stopped"):
        await refused[0]
    watched.assert_released()
