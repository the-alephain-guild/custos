"""Readiness checks the engine's actual state, not the mode it was asked to run in.

``EngineReadinessChecks`` calls itself "evidence that a created task has crossed every
mandatory ready boundary". Three of its seven fields were not evidence of anything:

* ``reconciliation_initialized`` was ``trading_mode == "sandbox"`` -- **inverted**.
  Sandbox is the one mode where reconciliation is switched off (it fills locally against
  live prices; there is no exchange account to reconcile against, `_build_exec_plan`
  returns ``False``), while testnet and live are the modes where it actually runs. So the
  field was true exactly when nothing was reconciled, and false whenever something was --
  which made ``ready`` unreachable on testnet and live.
* ``portfolio_initialized`` was ``getattr(kernel, "portfolio", None) is not None``: a
  kernel always has one, so this was a constant.
* ``strategy_accepting_lifecycle`` was ``not task.done()`` -- character for character the
  same expression as ``node_task_alive`` two lines above.

Fixing only the first would have been worse than leaving all three. ``ready`` would have
gone from never true to true on two constants and a duplicate: a gate that never passes
is at least loud, and one that always passes is silent. So all three are replaced by
something the engine can actually be asked.

What makes the reconciliation check possible is the node's own start sequence: engines
start, clients connect, and then, if reconciliation is enabled, it runs -- and on failure
startup aborts rather than entering ``Running``. A node in ``Running`` is therefore proof
that the reconciliation step was passed, which is the closest thing to a completion signal
NautilusTrader offers; there is no ``reconciliation_complete`` flag to read.

**What 2.0 took away.** Two of the seven fields are now weaker than they were:

* the two connectivity fields have no per-client source any more. 2.0 exposes no
  ``check_connected`` to python at all, so both are answered by the node's state.
  Reaching ``Running`` does imply the connect phase passed, so readiness is not
  overstated -- but a venue that drops mid-run no longer shows here.
* ``reconciliation_initialized`` reads what the builder was told rather than what the
  engine confirms, because 2.0 offers no read-back. It is the deployment's
  configuration, not its behaviour.

Both are recorded in the upgrade plan against red line 0.3. They are noted here too
because a reader would otherwise take these fields for the evidence they used to be.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

pytest.importorskip("nautilus_trader")

from nautilus_trader.live import NodeState

from custos.core.engine_protocol import EngineLifecycleAuthority
from custos.engines.nautilus.host import NtTradingNodeHost, _NodeRuntime
from custos.engines.nautilus.portfolio_snapshot import NautilusPortfolioSnapshot


class _Task:
    def __init__(self, done: bool = False) -> None:
        self._done = done

    def done(self) -> bool:
        return self._done


def _runtime(
    *,
    node_running: bool = True,
    reconciliation: bool = True,
    portfolio_initialized: bool = True,
    strategies_running: tuple[bool, ...] = (True,),
    task=None,
    opens_under_release: bool = False,
) -> _NodeRuntime:
    """What the host captured at deploy, which is what readiness now reads.

    ``node_running`` stands where ``connected`` and ``trader_running`` used to be two
    separate knobs: in 2.0 they are one signal, and pretending otherwise here would
    describe a distinction the host can no longer make.
    """
    return _NodeRuntime(
        node=None,
        task=task or _Task(),
        handle=SimpleNamespace(state=NodeState.RUNNING if node_running else NodeState.STARTING),
        cache=None,
        portfolio=SimpleNamespace(is_initialized=lambda: portfolio_initialized),
        strategies=tuple(
            SimpleNamespace(is_running=lambda status=running: status)
            for running in strategies_running
        ),
        reconciliation_enabled=reconciliation,
        opens_under_release=opens_under_release,
    )


def _authority(trading_mode: str) -> EngineLifecycleAuthority:
    return EngineLifecycleAuthority.from_spec(
        {
            "deployment_instance_id": str(uuid4()),
            "deployment_spec_id": str(uuid4()),
            "deployment_spec_digest": "d" * 64,
            "generation": 1,
            "trading_mode": trading_mode,
        }
    )


class _SnapshotProvider:
    """Stands in for the real one, which needs a live cache and a venue.

    Readiness reads only ``reliable`` from it — whether the guard could ask this
    deployment what it is exposed to right now.
    """

    def __init__(self, reliable: bool) -> None:
        self._reliable = reliable

    def snapshot(self, runtime, currency=None):
        if self._reliable:
            return NautilusPortfolioSnapshot(
                venue="BINANCE",
                currency="USDT",
                equity=Decimal("1000"),
                positions=(),
                reliable=True,
            )
        return NautilusPortfolioSnapshot.unreliable("portfolio_prices_missing")


def _host_with(
    authority: EngineLifecycleAuthority,
    runtime,
    *,
    valuation_reliable: bool = True,
) -> NtTradingNodeHost:
    host = NtTradingNodeHost(tenant_id="tenant", runner_id="runner")
    instance = str(authority.deployment_instance_id)
    host._lifecycle_authorities[instance] = authority
    host._active_nodes[instance] = runtime
    host._portfolio_snapshot_provider = _SnapshotProvider(valuation_reliable)
    return host


async def _ready(authority, runtime, *, valuation_reliable: bool = True) -> bool:
    """True when readiness is reached inside a deliberately tiny window."""
    host = _host_with(authority, runtime, valuation_reliable=valuation_reliable)
    try:
        await host.wait_ready(authority, timeout_secs=0.05)
    except TimeoutError:
        return False
    return True


# ---------------------------------------------------------------------------
# reconciliation_initialized
# ---------------------------------------------------------------------------


async def test_a_testnet_node_can_become_ready_at_all() -> None:
    """The regression the old expression made impossible.

    With ``reconciliation_initialized = trading_mode == "sandbox"``, this could never
    pass -- ``ready`` requires every field, so the offline lane's readiness was
    permanently false on the only modes that reach a venue.
    """
    authority = _authority("testnet")

    assert await _ready(authority, _runtime())


async def test_readiness_waits_for_the_trader_to_start() -> None:
    """A trader that has not started is a kernel that has not cleared reconciliation."""
    authority = _authority("testnet")

    assert not await _ready(authority, _runtime(node_running=False))


async def test_reconciliation_switched_off_on_a_real_venue_is_not_ready() -> None:
    """Testnet and live reconcile against exchange state; that is not optional there.

    Without this the check would pass on a misconfigured deployment purely because the
    trader started -- which it does whether reconciliation ran or was skipped.
    """
    authority = _authority("testnet")

    assert not await _ready(authority, _runtime(reconciliation=False))


async def test_sandbox_is_ready_although_reconciliation_never_runs() -> None:
    """Sandbox has no exchange account, so there is nothing to reconcile and that is fine.

    This is the one thing the old expression got right, and it has to keep working.
    """
    authority = _authority("sandbox")

    runtime = _runtime(reconciliation=False, portfolio_initialized=False)
    runtime.portfolio.account = lambda venue: object() if str(venue) == "BINANCE" else None
    assert await _ready(authority, runtime)


# ---------------------------------------------------------------------------
# portfolio_initialized
# ---------------------------------------------------------------------------


async def test_native_sandbox_uses_the_funded_account_without_venue_reconciliation():
    from nautilus_trader.adapters.sandbox import SandboxExecutionClientFactory
    from nautilus_trader.common import Environment
    from nautilus_trader.live import LiveNode
    from nautilus_trader.model import TraderId, Venue
    from nautilus_trader.trading import Strategy

    from custos.engines.nautilus import venue_binance

    class IdleStrategy(Strategy):
        def on_start(self):
            pass

        def on_stop(self):
            pass

    builder = LiveNode.builder("ready", TraderId("READY-001"), Environment.SANDBOX)
    builder = builder.with_reconciliation(False)
    builder = builder.with_delay_post_stop_secs(0).with_delay_shutdown_secs(0)
    config = venue_binance.build_exec_client_config_sandbox(
        {"connector": "binance"}, {}, ["1000 USDT"]
    )
    node = builder.add_simulated_exec_client(
        "BINANCE", SandboxExecutionClientFactory(), config
    ).build()
    strategy = IdleStrategy()
    node.add_strategy(strategy)
    handle, portfolio = node.handle(), node.portfolio
    task = asyncio.create_task(node.run_async())
    authority = _authority("sandbox")
    runtime = replace(
        _runtime(reconciliation=False),
        task=task,
        handle=handle,
        portfolio=portfolio,
        strategies=(strategy,),
    )
    host = _host_with(authority, runtime)
    try:
        for _ in range(120):
            if handle.state == NodeState.RUNNING or task.done():
                break
            await asyncio.sleep(0.05)
        assert handle.state == NodeState.RUNNING
        assert strategy.is_running()
        assert portfolio.account(Venue("BINANCE")) is not None
        assert await host.deployment_ready(str(authority.deployment_instance_id))
    finally:
        handle.stop()
        await asyncio.wait_for(asyncio.shield(task), timeout=20)
        node.dispose()
    assert not strategy.is_running()
    assert not await host.deployment_ready(str(authority.deployment_instance_id))


async def test_sandbox_without_a_simulated_account_cannot_be_ready():
    runtime = _runtime(reconciliation=False)
    runtime.portfolio.account = lambda venue: None
    assert not await _ready(_authority("sandbox"), runtime)


async def test_unstarted_native_components_cannot_report_ready() -> None:
    from nautilus_trader.backtest import BacktestEngine
    from nautilus_trader.config import BacktestEngineConfig, LoggerConfig
    from nautilus_trader.trading import Strategy

    engine = BacktestEngine(BacktestEngineConfig(logging=LoggerConfig(bypass_logging=True)))
    try:
        strategy = Strategy()
        assert strategy.is_running() is False
        assert engine.portfolio.is_initialized() is False
        authority = _authority("live")
        runtime = replace(
            _runtime(opens_under_release=True), portfolio=engine.portfolio, strategies=(strategy,)
        )
        host = _host_with(authority, runtime)
        checks = await host._readiness_checks(authority, runtime)
        assert checks.portfolio_initialized is False
        assert checks.strategy_accepting_lifecycle is False
        assert not checks.ready
    finally:
        engine.dispose()


async def test_an_uninitialised_portfolio_is_not_ready() -> None:
    """The old check asked whether the attribute existed, which it always does."""
    authority = _authority("testnet")

    assert not await _ready(authority, _runtime(portfolio_initialized=False))


def test_the_stand_in_portfolio_names_the_attribute_the_real_one_has() -> None:
    """A stand-in built to match the code cannot catch the code naming it wrong.

    The check read ``portfolio.initialized`` while Nautilus 2 renamed it to
    ``is_initialized``. The stand-in above was spelled the same way, so every
    test here passed and the first real testnet deployment raised
    AttributeError inside the readiness probe — after the node was up and
    connected, which is the worst place to find a typo.

    Pinning the stand-in to the real class is what makes this suite able to
    see a rename instead of mirroring it.
    """
    from nautilus_trader.portfolio import Portfolio

    attribute = "is_initialized"
    assert callable(getattr(Portfolio, attribute, None)), (
        f"Nautilus no longer exposes Portfolio.{attribute}; the readiness check "
        "and the stand-in in this file both read it"
    )
    assert callable(getattr(_runtime().portfolio, attribute, None)), (
        "the stand-in portfolio must carry the attribute the real one has, or "
        "this suite cannot tell a working check from a misspelled one"
    )


# ---------------------------------------------------------------------------
# portfolio_valuation_ready
# ---------------------------------------------------------------------------


async def test_a_deployment_that_cannot_be_valued_is_not_ready() -> None:
    """Readiness is what the exposure guard waits on before asking about exposure.

    It asks ``get_open_notional``, which raises unless the snapshot is reliable. A
    boundary that says ready while valuation is still unreliable sends the guard
    straight into the failure the wait exists to avoid.
    """
    authority = _authority("testnet")

    assert not await _ready(authority, _runtime(), valuation_reliable=False)


async def test_the_same_deployment_is_ready_once_it_can_be_valued() -> None:
    """The other half: this must not become a gate that never opens.

    Nothing else changes between the two — only whether the snapshot is reliable —
    so a deployment held by this check is held by this check alone.
    """
    authority = _authority("testnet")

    assert await _ready(authority, _runtime(), valuation_reliable=True)


async def test_a_position_that_has_no_price_yet_holds_the_deployment() -> None:
    """The failure this was written for, named the way the engine names it.

    A fresh subscription has not delivered a mark price when the guard first looks,
    and any open position is enough to need one. The account being empty is what
    made this invisible: with nothing to value, nothing is missing.
    """
    authority = _authority("testnet")
    host = _host_with(authority, _runtime(), valuation_reliable=False)

    checks = await host._readiness_checks(authority, _runtime())

    assert not checks.portfolio_valuation_ready
    assert not checks.ready
    # Everything else passed: this is the one boundary not crossed.
    assert checks.node_task_alive
    assert checks.portfolio_initialized
    assert checks.strategy_accepting_lifecycle


# ---------------------------------------------------------------------------
# strategy_accepting_lifecycle
# ---------------------------------------------------------------------------


async def test_a_strategy_that_is_not_running_is_not_ready() -> None:
    """Distinct from node_task_alive, which it used to duplicate exactly.

    The task is alive here, so the old expression said yes while nothing was trading.
    """
    authority = _authority("testnet")

    assert not await _ready(
        authority, _runtime(strategies_running=(False,), task=_Task(done=False))
    )


async def test_one_stopped_strategy_among_several_is_not_ready() -> None:
    authority = _authority("testnet")

    assert not await _ready(authority, _runtime(strategies_running=(True, False)))


async def test_a_node_with_no_strategies_is_not_ready() -> None:
    """Nothing is accepting lifecycle commands if nothing was added."""
    authority = _authority("testnet")

    assert not await _ready(authority, _runtime(strategies_running=()))


# ---------------------------------------------------------------------------
# The receipt still reports what was checked
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# The same answer, asked without waiting
#
# The offline lane's exposure guard runs on its own clock and cannot block on
# ``wait_ready``; it needs to poll. Both answers come from one computation on purpose --
# a guard that decided readiness differently from the lifecycle wait would be a second
# opinion about the same fact, and the two would drift.
# ---------------------------------------------------------------------------


async def test_a_ready_deployment_answers_the_poll() -> None:
    authority = _authority("testnet")
    host = _host_with(authority, _runtime())

    assert await host.deployment_ready(str(authority.deployment_instance_id)) is True


async def test_a_deployment_still_starting_answers_no() -> None:
    authority = _authority("testnet")
    host = _host_with(authority, _runtime(node_running=False))

    assert await host.deployment_ready(str(authority.deployment_instance_id)) is False


async def test_an_unknown_deployment_is_not_ready() -> None:
    """Fail closed on the readiness side too: unknown is not ready."""
    authority = _authority("testnet")
    host = _host_with(authority, _runtime())

    assert await host.deployment_ready("no-such-instance") is False


async def test_the_poll_and_the_wait_agree() -> None:
    """Same node, same verdict -- they must not be two opinions."""
    authority = _authority("testnet")
    host = _host_with(authority, _runtime(portfolio_initialized=False))

    assert await host.deployment_ready(str(authority.deployment_instance_id)) is False
    try:
        await host.wait_ready(authority, timeout_secs=0.05)
    except TimeoutError:
        return
    raise AssertionError("wait_ready said ready while the poll said not ready")


async def test_the_sandbox_host_is_ready_as_soon_as_it_has_deployed() -> None:
    """The simulation is in-process: there is no venue state to wait for.

    It still has to answer, or the guard would treat the whole sandbox lane as an engine
    that cannot report readiness and log that on every deployment.
    """
    from uuid import uuid4

    from custos.engines.nautilus.host import SandboxSimulationHost

    host = SandboxSimulationHost()
    instance = str(uuid4())
    assert await host.deployment_ready(instance) is False

    await host.deploy(
        {
            "deployment_instance_id": instance,
            "deployment_spec_id": str(uuid4()),
            "deployment_spec_digest": "d" * 64,
            "generation": 1,
            "trading_mode": "sandbox",
            "pairs": ["BTC-USDT"],
        },
        {},
        SimpleNamespace(activation_id="activation-test", strategy=object()),
    )

    assert await host.deployment_ready(instance) is True


async def test_the_receipt_carries_the_checks_that_passed() -> None:
    authority = _authority("testnet")
    host = _host_with(authority, _runtime())

    receipt = await host.wait_ready(authority, timeout_secs=0.05)

    assert receipt.checks.ready
    assert receipt.checks.reconciliation_initialized
    assert receipt.checks.portfolio_initialized
    assert receipt.checks.strategy_accepting_lifecycle


async def test_live_is_ready_only_where_a_release_holds_its_orders_back() -> None:
    authority = _authority("live")
    instance = str(authority.deployment_instance_id)

    async def wait(**options):
        host = _host_with(authority, _runtime(**options))
        host._runner_safety_boundaries[instance] = object()
        host._runner_fact_contexts[instance] = object()
        return await host.wait_ready(authority, timeout_secs=0.05)

    with pytest.raises(RuntimeError, match="live is closed"):
        await wait()
    assert (await wait(opens_under_release=True)).checks.ready
    with pytest.raises(TimeoutError):
        await wait(opens_under_release=True, node_running=False)
