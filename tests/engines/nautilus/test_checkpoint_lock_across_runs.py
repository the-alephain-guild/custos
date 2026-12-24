"""One deployment instance run again in the same process, on real LiveNodes and with a real
toolkit strategy that keeps a checkpoint.

The strategy holds its checkpoint directory's lock for as long as it is not disposed of.
However a run ends -- stopped, over by itself, or failed at its start -- the instance's next
run must find the directory free. The nodes are NautilusTrader's own, with a locally
simulated execution client and no data feed, so nothing here reaches a venue.
"""

from __future__ import annotations

import asyncio
import gc
from pathlib import Path

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter.protective_checkpoint import (  # noqa: E402
    CheckpointLock,
    CheckpointLocked,
)
from nautilus_trader.adapters.sandbox import SandboxExecutionClientFactory  # noqa: E402
from nautilus_trader.common import Environment  # noqa: E402
from nautilus_trader.live import LiveNode, NodeState  # noqa: E402

from custos.engines.nautilus import host as nautilus_host  # noqa: E402
from custos.engines.nautilus import venue_binance  # noqa: E402
from custos.engines.nautilus.host import NtTradingNodeHost  # noqa: E402
from custos.engines.nautilus.strategy_run_declaration import (  # noqa: E402
    PROTECTIVE_CHECKPOINTS,
)
from tests.fixtures.leverage import account_at_the_signed_leverage  # noqa: E402, F401
from tests.test_nt_trading_node_host import _credential, _spec  # noqa: E402
from tests.toolkit.test_protective_slots_on_engine import (  # noqa: E402
    _PRICES,
    _config,
    _Scripted,
)


class _OfflineBuilder:
    """NautilusTrader's own builder, given a simulated execution client whatever the mode
    and no data client."""

    def __init__(self, name, trader_id, _environment) -> None:
        self._builder = LiveNode.builder(name, trader_id, Environment.SANDBOX)
        self._builder = (
            self._builder.with_delay_post_stop_secs(0)
            .with_delay_shutdown_secs(0)
            .with_timeout_disconnection_secs(1)
        )

    def with_logging(self, config):
        self._builder = self._builder.with_logging(config)
        return self

    def with_reconciliation(self, _wanted):
        self._builder = self._builder.with_reconciliation(False)
        return self

    def with_exec_engine_config(self, _config):
        return self

    def __getattr__(self, name):
        if name.startswith("with_"):
            return lambda *_args: self
        raise AttributeError(name)

    def add_data_client(self, *_args):
        return self

    def add_exec_client(self, name, _factory, _config):
        config = venue_binance.build_exec_client_config_sandbox(
            {"connector": "binance_perpetual"}, {}, ["10000 USDT"]
        )
        self._builder = self._builder.add_simulated_exec_client(
            name, SandboxExecutionClientFactory(), config
        )
        return self

    def build(self):
        return self._builder.build()


class _OfflineNodeType:
    builder = staticmethod(_OfflineBuilder)


class _Artifact:
    """What activation hands the host: a fresh strategy for every run."""

    activation_id = "activation-checkpoint"

    def __init__(self, directory: Path, kind: type[_Scripted] = _Scripted) -> None:
        self._directory, self.kind = directory, kind
        self.made: list[_Scripted] = []

    def create_strategy(self) -> _Scripted:
        self.made.append(self.kind(_config(self._directory), {}, _PRICES))
        return self.made[-1]


class _FailsToStart(_Scripted):
    def on_strategy_start(self) -> None:
        raise RuntimeError("an indicator could not be built")


@pytest.fixture(autouse=True, scope="module")
def _dropped_on_this_thread():
    """What a test's event loop still held is free only once that loop is closed. Strategies
    and nodes may only be dropped on the thread that made them, so they go here."""
    yield
    gc.collect()


@pytest.fixture
def run(monkeypatch, tmp_path):
    monkeypatch.setattr(nautilus_host, "LiveNode", _OfflineNodeType)
    root = tmp_path.resolve() / "arx"
    root.mkdir(mode=0o700)
    host = NtTradingNodeHost(state_root=root)
    artifact = _Artifact(tmp_path)
    spec = _spec(
        "checkpoint-lock",
        trading_mode="testnet",
        leverage=_config(tmp_path).trading.leverage,
        log_level="ERROR",
    )
    directory = root / PROTECTIVE_CHECKPOINTS / spec["deployment_instance_id"]
    yield host, artifact, spec, directory
    # A node may only be dropped on the thread that made it, so not by a later collection.
    artifact.made.clear()
    gc.collect()


def _held(directory: Path) -> bool:
    try:
        CheckpointLock.acquire(directory).release()
    except CheckpointLocked:
        return True
    return False


async def _running(host: NtTradingNodeHost, artifact: _Artifact, spec: dict):
    """Deploy, and wait until the strategy has started and holds its directory."""
    await host.deploy(spec, _credential(), artifact)
    runtime = host._active_nodes[spec["deployment_instance_id"]]
    for _ in range(500):
        if runtime.handle.state == NodeState.RUNNING or runtime.task.done():
            break
        await asyncio.sleep(0.01)
    assert runtime.handle.state == NodeState.RUNNING and artifact.made[-1]._checkpoint.active
    return runtime


async def _settled(host: NtTradingNodeHost, spec: dict, runtime) -> None:
    """The run is over, and the host has seen that it is."""
    await asyncio.wait({runtime.task}, timeout=30)
    for _ in range(500):
        if spec["deployment_instance_id"] not in host._active_nodes:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the host still holds a node whose run is over")


async def test_an_instance_stopped_and_deployed_again_takes_its_directory(run) -> None:
    host, artifact, spec, directory = run
    await _running(host, artifact, spec)
    assert _held(directory)
    await host.stop(spec["deployment_instance_id"])
    assert not _held(directory)
    await _running(host, artifact, spec)
    assert _held(directory) and len(artifact.made) == 2
    await host.stop(spec["deployment_instance_id"])


async def test_a_run_that_ends_by_itself_lets_go_of_the_directory(run) -> None:
    """Nobody stops an instance whose node is gone: the next thing is a new run of it."""
    host, artifact, spec, directory = run
    runtime = await _running(host, artifact, spec)
    runtime.handle.stop()
    await _settled(host, spec, runtime)
    assert not _held(directory)
    await _running(host, artifact, spec)
    await host.stop(spec["deployment_instance_id"])


async def test_a_run_that_fails_at_its_start_lets_go_of_the_directory(run) -> None:
    host, artifact, spec, directory = run
    artifact.kind = _FailsToStart
    await host.deploy(spec, _credential(), artifact)
    runtime = host._active_nodes[spec["deployment_instance_id"]]
    await _settled(host, spec, runtime)
    assert runtime.task.exception() is not None
    assert not _held(directory)
    artifact.kind = _Scripted
    await _running(host, artifact, spec)
    await host.stop(spec["deployment_instance_id"])
    assert not _held(directory)


async def test_a_run_that_ends_during_its_shutdown_policy_lets_go_of_the_directory(run) -> None:
    """The policy fails with it, so that stop never comes to releasing the node."""
    host, artifact, spec, directory = run
    runtime = await _running(host, artifact, spec)

    async def ends_meanwhile(*_args) -> None:
        runtime.handle.stop()
        await _settled(host, spec, runtime)
        raise RuntimeError("shutdown venue state could not be confirmed")

    host._apply_shutdown_policy = ends_meanwhile
    with pytest.raises(RuntimeError, match="could not be confirmed"):
        await host.stop(spec["deployment_instance_id"])
    assert not _held(directory)
