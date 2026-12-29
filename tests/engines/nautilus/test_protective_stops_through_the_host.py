"""Strategy-priced protective stops through the host: deployed, stopped, deployed again.

The host, the toolkit strategy and the runner's order gate are the real ones; the venue is
a simulated one that keeps positions and orders from one run to the next
(``tests.fixtures.simulated_venue_node``). What is asserted is what the venue holds, what
the strategy's file says and what the host reports.
"""

from __future__ import annotations

import asyncio
import gc
from decimal import Decimal
from pathlib import Path

import pytest
from structlog.testing import capture_logs

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter import protective_checkpoint  # noqa: E402
from custos_toolkit_nautilus.adapter.protective_checkpoint import (  # noqa: E402
    CHECKPOINT_NAME,
    CheckpointLock,
    decode_checkpoint,
)
from custos_toolkit_nautilus.adapter.protective_order_ids import owner_token  # noqa: E402
from custos_toolkit_nautilus.adapter.strategy_core import BlockReason  # noqa: E402
from nautilus_trader.model import OrderSide  # noqa: E402

from custos.engines.nautilus import host as nautilus_host  # noqa: E402
from custos.engines.nautilus.host import NtTradingNodeHost  # noqa: E402
from custos.engines.nautilus.runner_safety import (  # noqa: E402
    NautilusCachedOrderSemantics,
    install_order_gate,
)
from custos.engines.nautilus.strategy_run_declaration import (  # noqa: E402
    PROTECTIVE_CHECKPOINTS,
)
from tests.engines.nautilus.test_runner_safety_execution_boundary import (  # noqa: E402
    DEPLOYMENT_INSTANCE_ID,
    POLICY_ID,
    RunnerReservationBoundary,
    _breaker,
    _gate,
    _Store,
)
from tests.fixtures.leverage import account_at_the_signed_leverage  # noqa: E402, F401
from tests.fixtures.simulated_venue_node import SimulatedVenue  # noqa: E402
from tests.test_nt_trading_node_host import _credential, _spec  # noqa: E402
from tests.toolkit.test_protective_slots_on_engine import (  # noqa: E402
    _INSTRUMENT,
    _PRICES,
    _USDT,
    _VENUE,
    _config,
    _enter,
    _protect,
    _Scripted,
)

D = Decimal
_KEY = str(_INSTRUMENT.id)
_QUARANTINED = (BlockReason.QUARANTINED, _KEY)
_FLATTEN = {
    "schema_version": 1,
    "position_policy": "flatten",
    "confirmation_timeout_secs": 1,
}


class _GatedHost(NtTradingNodeHost):
    """The host with the order gate the signed lane installs, on a store in memory. The
    signed fact stream that lane also requires is not what these tests are about."""

    def __init__(self, **options) -> None:
        super().__init__(**options)
        self.store = _Store([])
        self.breaker = _breaker()
        self.refusals: list = []
        self.boundary: RunnerReservationBoundary | None = None
        self.add_observation_sinks(
            order=lambda _instance, event: self.boundary.on_order_event(event),
            position=lambda _instance, _event: None,
        )

    def _attach_runtime_bridges(self, instance, strategy, cache, *args, **options):
        bridge = super()._attach_runtime_bridges(instance, strategy, cache, *args, **options)
        self.boundary = RunnerReservationBoundary(
            store=self.store,
            runtime_id=DEPLOYMENT_INSTANCE_ID,
            policy_id=POLICY_ID,
            fallback_breaker=self.breaker,
            trading_mode="testnet",
            semantics=NautilusCachedOrderSemantics(cache),
        )
        install_order_gate(
            strategy, _gate(self.boundary, self.refusals, client_order_id_len_limit=36)
        )
        return bridge


class _Runs:
    """One deployment instance and the venue it trades on."""

    def __init__(
        self, tmp_path: Path, monkeypatch, *, root: bool = True, answers_after_secs: int = 0
    ) -> None:
        self.venue = SimulatedVenue(
            _INSTRUMENT, _VENUE, _USDT, answers_after_secs=answers_after_secs
        )
        monkeypatch.setattr(nautilus_host, "LiveNode", self.venue.node_type())
        self._directory = tmp_path
        self.root = tmp_path.resolve() / "arx"
        self.root.mkdir(mode=0o700)
        self.host = _GatedHost(state_root=self.root if root else None)
        self.host._shutdown_poll_secs = 0
        self.host._shutdown_close_retry_secs = 0.05
        self.host._containment_confirm_secs = 0.3
        self.strategy: _Scripted | None = None
        self.spec = _spec(
            "protective-stops",
            trading_mode="testnet",
            leverage=_config(tmp_path).trading.leverage,
        )
        self.instance = self.spec["deployment_instance_id"]

    activation_id = "activation-protective"

    def create_strategy(self) -> _Scripted:
        return self.strategy

    async def deploy(
        self, script: dict | None = None, *, policy: dict | None = None, kind=_Scripted
    ) -> _Scripted:
        # The first bar of a run is not one the script counts.
        script = {index - 1: action for index, action in (script or {}).items()}
        self.strategy = kind(_config(self._directory), script, _PRICES)
        spec = self.spec if policy is None else {**self.spec, "shutdown_policy": policy}
        await self.host.deploy(spec, _credential(), self)
        await asyncio.sleep(0)
        return self.strategy

    async def bar(self, ohlc: tuple[str, str, str, str] | None = None) -> None:
        self.venue.bar(self.strategy._derive_bar_type_for_pair("BTC-USDT"), ohlc)
        for _ in range(3):
            await asyncio.sleep(0)

    async def stop(self) -> None:
        await self.host.stop(self.instance)

    @property
    def held(self) -> list[Decimal]:
        return [p.signed_qty for p in self.venue.cache.positions_open()]

    @property
    def resting(self) -> list[tuple[str, Decimal, Decimal, bool]]:
        return [
            (
                str(o.client_order_id),
                o.quantity.as_decimal(),
                o.trigger_price.as_decimal(),
                o.is_reduce_only,
            )
            for o in self.venue.cache.orders_open()
        ]

    @property
    def stops(self) -> list[tuple[Decimal, Decimal]]:
        return [(quantity, price) for _id, quantity, price, _reduces in self.resting]

    @property
    def directory(self) -> Path:
        return self.root / PROTECTIVE_CHECKPOINTS / self.instance

    def section(self):
        strategy_id = str(self.strategy.strategy_id)
        document = decode_checkpoint(
            (self.directory / CHECKPOINT_NAME).read_bytes(),
            strategy_id=strategy_id,
            owner=owner_token(strategy_id),
        )
        return document.section(_KEY)


def _over(runs: _Runs) -> None:
    """Strategies and engines may only be dropped on the thread that made them, so not by a
    later collection."""
    runs.venue.close()
    runs.strategy = None
    runs.host._active_nodes.clear()
    gc.collect()


@pytest.fixture(autouse=True, scope="module")
def _dropped_on_this_thread():
    """What a test's event loop still held is free only once that loop is closed. Strategies
    and nodes may only be dropped on the thread that made them, so they go here."""
    yield
    gc.collect()


@pytest.fixture
def runs(tmp_path, monkeypatch):
    made = _Runs(tmp_path, monkeypatch)
    yield made
    _over(made)


async def _entered(runs: _Runs, **options) -> _Scripted:
    """A first run that has bought six at 100, protected at 90."""
    strategy = await runs.deploy({1: _enter("600")}, **options)
    for _ in range(3):
        await runs.bar()
    assert (runs.held, runs.stops) == ([6.0], [(D("6"), D("90.0"))])
    return strategy


# ---- from one run to the next --------------------------------------------------------------


async def test_the_next_run_takes_the_stops_back_as_the_file_has_them(runs) -> None:
    """The same order at the venue, known to the new strategy, which goes on from it: a
    tighter price is taken, a looser one is not."""
    first = await _entered(runs)
    before, resting = runs.section(), runs.resting
    await runs.stop()
    assert not first._checkpoint.active and runs.resting == resting

    second = await runs.deploy({1: _protect("85"), 2: _protect("92")})
    after = runs.section()
    assert (second.checkpoint_directory, second.reconciliation_confirmed) == (
        runs.directory,
        "binance_perpetual",
    )
    assert (after.state, after.position, after.slots) == ("open", before.position, before.slots)
    assert second.block_reasons == frozenset() and runs.resting == resting
    for _ in range(3):
        await runs.bar()
    assert [d.action.name for d in second.decisions][0] == "REFUSED"
    assert runs.held == [6.0] and len(runs.resting) == 1
    await runs.stop()
    CheckpointLock.acquire(runs.directory).release()


async def test_a_position_closed_while_no_run_was_there_is_closed_for_the_next(runs) -> None:
    """The reconciliation was confirmed, so no position is a position that closed: nothing
    is paused and the strategy trades again."""
    await _entered(runs)
    await runs.stop()
    runs.venue.tick("85")
    assert (runs.held, runs.resting) == ([], [])
    runs.venue.tick("100")
    second = await runs.deploy({1: _enter("600")})
    assert second.block_reasons == frozenset() and runs.section().state == "flat"
    for _ in range(3):
        await runs.bar()
    assert (runs.held, runs.stops) == ([6.0], [(D("6"), D("90.0"))])
    await runs.stop()


async def test_where_nothing_confirms_the_reconciliation_it_stays_quarantined(
    runs, monkeypatch
) -> None:
    """The toolkit's table does not have the venue: a query that failed would look the
    same as no position."""
    await _entered(runs)
    await runs.stop()
    runs.venue.tick("85")
    monkeypatch.setattr(protective_checkpoint, "RECONCILIATION_CONFIRMING_VENUES", frozenset())
    second = await runs.deploy({1: _enter("600")})
    assert second.reconciliation_confirmed is None
    assert second.block_reasons == frozenset({_QUARANTINED})
    for _ in range(3):
        await runs.bar()
    assert runs.held == []
    # What an operator's word would do, were there a way to give it to a running node.
    assert second.confirm_instrument_flat(_INSTRUMENT.id) is True
    assert second.block_reasons == frozenset()
    await runs.stop()


async def test_a_reconciliation_that_failed_confirms_nothing_and_starts_nothing(runs) -> None:
    await _entered(runs)
    await runs.stop()
    resting = runs.resting
    runs.venue.reconciliation_error = RuntimeError("the venue did not answer")
    second = await runs.deploy()
    runtime = runs.host._active_nodes.get(runs.instance)
    if runtime is not None:
        await asyncio.wait({runtime.task}, timeout=10)
    await asyncio.sleep(0)
    assert second.reconciliation_confirmed is None and not second._started
    assert runs.instance not in runs.host._active_nodes and runs.resting == resting


async def test_without_a_state_root_the_next_run_covers_and_waits(tmp_path, monkeypatch) -> None:
    """Nothing says what the position is: it keeps its stop, nothing new is taken on."""
    runs = _Runs(tmp_path, monkeypatch, root=False)
    try:
        await _entered(runs)
        await runs.stop()
        second = await runs.deploy({1: _enter("600")})
        for _ in range(3):
            await runs.bar()
        assert second.block_reasons == frozenset({_QUARANTINED})
        assert (runs.held, runs.stops) == ([6.0], [(D("6"), D("90.0"))])
        assert not (runs.root / "state").exists()
        await runs.stop()
    finally:
        _over(runs)


# ---- a flatten that does not finish ----------------------------------------------------------


async def _gives_up(runs: _Runs, how: str) -> type[BaseException]:
    """A stop under a flatten policy that ends without the position closed."""
    host = runs.host
    if how == "the venue answers nothing":
        runs.venue.quiet = True
        with pytest.raises(RuntimeError, match="flatten confirmation timed out"):
            await runs.stop()
        runs.venue.quiet = False
        return RuntimeError
    if how == "the close fails":
        closes = host.flatten_positions

        async def fails(*_args) -> None:
            raise ConnectionError("the engine went away")

        host.flatten_positions = fails
        with pytest.raises(ConnectionError, match="went away"):
            await runs.stop()
        host.flatten_positions = closes
        return ConnectionError
    runs.venue.quiet = True
    stopping = asyncio.create_task(runs.stop())
    await asyncio.sleep(0.05)
    (in_flight,) = host._stops_in_flight.values()
    in_flight.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping
    runs.venue.quiet = False
    return asyncio.CancelledError


_WAYS = ["the venue answers nothing", "the close fails", "the stop is cancelled"]


@pytest.mark.parametrize("how", _WAYS)
async def test_a_flatten_given_up_leaves_the_position_covered(runs, how) -> None:
    """At the venue, through the runner's own gate, and frozen or not: it only reduces. The
    stop asked for again then closes it."""
    strategy = await _entered(runs, policy=_FLATTEN)
    (first,) = runs.resting
    runs.host.breaker.fail_closed("a test")
    await _gives_up(runs, how)
    assert runs.host.attached(runs.instance) and strategy.is_running()
    for _ in range(3):
        await asyncio.sleep(0)
    assert runs.held == [6.0]
    assert len(runs.resting) == 1, "nothing covers the position"
    (now,) = runs.resting
    assert now[0] != first[0] and now[1:] == (D("6"), D("90.0"), True)
    assert runs.host.refusals == []
    assert (BlockReason.MANUAL, None) in strategy.block_reasons
    for _ in range(3):
        await runs.bar()
    assert runs.resting == [now], "a bar finds it covered"

    await runs.stop()
    assert (runs.held, runs.resting) == ([], [])
    assert not runs.host.attached(runs.instance)


@pytest.mark.parametrize("how", _WAYS)
async def test_the_strategys_failure_to_cover_does_not_hide_the_stops(runs, how) -> None:
    """Whoever asked for the stop is told what became of it."""

    class _Fails(_Scripted):
        def shutdown_incomplete(self) -> None:
            raise ValueError("no order could be built")

    await _entered(runs, policy=_FLATTEN, kind=_Fails)
    with capture_logs() as events:
        await _gives_up(runs, how)
    (said,) = [e for e in events if e["event"] == "nt_shutdown_flatten_give_up_failed"]
    assert (said["error_type"], said["log_level"]) == ("ValueError", "error")


def test_a_strategy_of_another_kind_is_not_told_that_a_flatten_was_given_up() -> None:
    with capture_logs() as events:
        NtTradingNodeHost._give_up_flatten("instance", (object(),))
    assert events == []


async def test_a_flatten_that_finishes_is_not_given_up(runs) -> None:
    strategy = await _entered(runs, policy=_FLATTEN)
    given_up: list = []
    strategy.shutdown_incomplete = lambda: given_up.append(True)
    await runs.stop()
    assert (runs.held, runs.resting, given_up) == ([], [], [])


async def test_a_preserving_stop_that_fails_gives_up_no_flatten(runs) -> None:
    strategy = await _entered(runs)
    given_up: list = []
    strategy.shutdown_incomplete = lambda: given_up.append(True)

    async def fails(*_args, **_options) -> None:
        raise RuntimeError("could not be confirmed")

    runs.host._preserve_and_confirm_shutdown = fails
    with pytest.raises(RuntimeError, match="could not be confirmed"):
        await runs.stop()
    assert given_up == [] and len(runs.resting) == 1


# ---- closes for a quarantined position -------------------------------------------------------


def _quarantine(strategy: _Scripted) -> None:
    (ctx,) = strategy._contexts.values()
    with strategy._checkpoint.event():
        strategy._checkpoint.quarantine(ctx, "a test")


async def test_containment_closes_a_quarantined_position(runs) -> None:
    """The breaker's flatten, which declares no shutdown. The stop left over goes with it."""
    strategy = await _entered(runs)
    _quarantine(strategy)
    runs.host.breaker.fail_closed("a test")
    with capture_logs() as events:
        await runs.host.flatten_positions(runs.instance, "drawdown_breach")
    for _ in range(3):
        await asyncio.sleep(0)
    assert (runs.held, runs.resting) == ([], [])
    assert "nt_containment_confirmed" in [e["event"] for e in events]
    assert _QUARANTINED not in strategy.block_reasons
    await runs.stop()


@pytest.mark.parametrize("quarantined", [False, True], ids=["as recorded", "quarantined"])
async def test_an_emergency_close_passes_the_gate_at_once(runs, quarantined) -> None:
    """Nothing of it is held back to be sent on later: a close reserves nothing."""
    strategy = await _entered(runs)
    if quarantined:
        _quarantine(strategy)
    runs.host.breaker.fail_closed("a test")
    strategy.emergency_close()
    for _ in range(3):
        await asyncio.sleep(0)
    assert (runs.held, runs.resting, runs.host.refusals) == ([], [], [])
    await runs.stop()


async def test_an_order_the_strategy_turns_down_is_said_to_be(runs) -> None:
    """Through the installed gate: the caller hears it and nothing stays reserved."""
    strategy = await _entered(runs)
    _quarantine(strategy)
    order = strategy.order_factory.market(
        instrument_id=_INSTRUMENT.id, order_side=OrderSide.BUY, quantity=_INSTRUMENT.make_qty(1)
    )
    assert strategy.submit_order(order) is False
    reserved = [e for e in runs.host.store.log if e[1]["client_order_id"] == order.client_order_id]
    released = [e[1]["client_order_id"] for e in runs.host.store.log if e[0] == "release"]
    assert str(order.client_order_id) in released and reserved == []
    assert runs.held == [6.0]
    await runs.stop()
