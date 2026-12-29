"""What the host declares to a strategy before the node gets it, and what it refuses.

The strategy double takes every declaration a released toolkit takes, in the order they
come. What is asserted is what it was told, what is on disk, and that a refused
deployment built nothing and holds nothing.
"""

from __future__ import annotations

import asyncio
import errno
import gc
import inspect
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from structlog.testing import capture_logs

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter import protective_checkpoint  # noqa: E402
from nautilus_trader.common import Environment  # noqa: E402
from nautilus_trader.config import LoggerConfig  # noqa: E402
from nautilus_trader.live import LiveNode  # noqa: E402
from nautilus_trader.model import OmsType, TraderId  # noqa: E402
from nautilus_trader.trading import Strategy, StrategyConfig  # noqa: E402

from custos.cli._daemon import _build_host  # noqa: E402
from custos.core.engine_protocol import (  # noqa: E402
    EngineDependencyUnavailable,
    EngineDeploymentRefused,
)
from custos.engines.nautilus import host as nautilus_host  # noqa: E402
from custos.engines.nautilus import strategy_run_declaration  # noqa: E402
from custos.engines.nautilus.host import NtTradingNodeHost  # noqa: E402
from custos.engines.nautilus.local_host import run_local_papertrade  # noqa: E402
from custos.engines.nautilus.papertrade_platform_opening import (  # noqa: E402
    _require_papertrade_strategy,
)
from custos.engines.nautilus.strategy_run_declaration import (  # noqa: E402
    confirm_reconciliation_at_start,
    declare_run,
    prepare_checkpoint_directory,
)
from tests.cli.test_cli_engine_dispatch import _ns  # noqa: E402
from tests.fixtures.fake_live_node import (  # noqa: E402
    FakeBuilder,
    FakeLiveNode,
    FakeLiveNodeType,
)
from tests.fixtures.leverage import account_at_the_signed_leverage  # noqa: E402, F401
from tests.fixtures.toolkit_identity import release_artifact, running  # noqa: E402
from tests.test_nt_trading_node_host import (  # noqa: E402
    _Artifact,
    _credential,
    _spec,
    _StrategyDouble,
)

_INSTANCE = "6f0f3bb0-8d2c-4d0b-9a61-0b6f1c1f2a77"


class _Toolkit(_StrategyDouble):
    """Takes what a released toolkit takes, and remembers the order."""

    def __init__(self, spec: dict) -> None:
        super().__init__(spec)
        self.told: list[tuple] = []

    def declare_run_environment(self, environment: str) -> None:
        self.told.append(("environment", environment))

    def declare_checkpoint_directory(self, path: Path) -> None:
        self.told.append(("directory", path))

    def declare_reconciliation_confirmed(self, venue: str) -> None:
        self.told.append(("confirmed", venue))

    def on_start(self) -> None:
        self.told.append(("started",))


class _InBetween(_StrategyDouble):
    """An unreleased toolkit build: it knows its environment and keeps no checkpoint."""

    def __init__(self, spec: dict) -> None:
        super().__init__(spec)
        self.told: list[tuple] = []

    def declare_run_environment(self, environment: str) -> None:
        self.told.append(("environment", environment))


@pytest.fixture(autouse=True)
def _fake_nodes(monkeypatch):
    monkeypatch.setattr(nautilus_host, "LiveNode", FakeLiveNodeType)
    FakeLiveNode.instances.clear()
    FakeBuilder.instances.clear()
    yield
    FakeLiveNode.instances.clear()
    FakeBuilder.instances.clear()
    gc.collect()  # a real node or strategy may only be dropped on this thread


@pytest.fixture
def root(tmp_path: Path) -> Path:
    directory = tmp_path.resolve() / "arx"
    directory.mkdir(mode=0o700)
    return directory


def _of(mode: str, **overrides) -> dict:
    if mode == "live":
        overrides = {
            "promotion_id": "33333333-3333-4333-8333-333333333333",
            "promotion_evidence_digest": "d" * 64,
            **overrides,
        }
    return _spec(f"declared-{mode}", trading_mode=mode, **overrides)


def _host(root: Path | None) -> NtTradingNodeHost:
    return NtTradingNodeHost(state_root=root, runtime_toolkit_identity=running())


async def _deploy(host: NtTradingNodeHost, spec: dict, strategy: object) -> None:
    artifact = (
        release_artifact(lambda: strategy)
        if spec["trading_mode"] == "live"
        else _Artifact(strategy=strategy)
    )
    await host.deploy(spec, _credential(), artifact)


def _directory(root: Path, spec: dict) -> Path:
    return root / "state" / "protective-checkpoints" / spec["deployment_instance_id"]


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


# ---- what is declared ----------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["testnet", "live"])
async def test_a_run_that_keeps_positions_is_told_its_environment_and_its_directory(
    root, mode
) -> None:
    spec = _of(mode)
    strategy, host = _Toolkit(spec), _host(root)
    before = os.umask(0)
    try:
        await _deploy(host, spec, strategy)
    finally:
        os.umask(before)
    directory = _directory(root, spec)
    assert strategy.told == [("environment", mode), ("directory", directory)]
    made = [directory, directory.parent, directory.parent.parent]
    assert [_mode(path) for path in made] == [0o700] * 3
    await host.stop(spec["deployment_instance_id"])


@pytest.mark.parametrize("mode", ["sandbox", "testnet", "live"])
def test_only_a_signed_run_that_keeps_positions_must_keep_its_risk_state(root, mode) -> None:
    class Keeps(_Toolkit):
        def require_kept_risk_state(self) -> None:
            self.told.append(("required",))

        def declare_earlier_run(self) -> None:
            self.told.append(("earlier",))

    def told(**known: bool) -> list[str]:
        strategy = Keeps(_of(mode))
        declare_run(strategy, instance_id=_INSTANCE, trading_mode=mode, state_root=None, **known)
        return [row[0] for row in strategy.told[1:]]

    kept = mode != "sandbox"
    assert told() == []
    assert told(signed=True) == (["required"] if kept else [])
    assert told(kept_risk_state_before=True) == (["earlier"] if kept else [])
    # A toolkit from before this has neither, and starts as it did.
    earlier = _Toolkit(_of(mode))
    declare_run(
        earlier,
        instance_id=_INSTANCE,
        trading_mode=mode,
        state_root=None,
        signed=True,
        kept_risk_state_before=True,
    )
    assert earlier.told == [("environment", mode)]


async def test_a_sandbox_is_told_its_environment_only(root) -> None:
    spec = _of("sandbox")
    strategy, host = _Toolkit(spec), _host(root)
    await _deploy(host, spec, strategy)
    strategy.on_start()
    assert strategy.told == [("environment", "sandbox"), ("started",)]
    assert list(root.iterdir()) == []
    await host.stop(spec["deployment_instance_id"])


@pytest.mark.parametrize("mode", ["testnet", "live"])
async def test_without_a_state_root_only_the_environment_is_declared_and_that_is_said(
    mode,
) -> None:
    spec = _of(mode)
    strategy, host = _Toolkit(spec), _host(None)
    with capture_logs() as events:
        await _deploy(host, spec, strategy)
    assert strategy.told == [("environment", mode)]
    (said,) = [e for e in events if e["event"] == "protective_checkpoint_directory_not_declared"]
    assert said["log_level"] == "warning"
    assert said["deployment_instance_id"] == spec["deployment_instance_id"]
    await host.stop(spec["deployment_instance_id"])


@pytest.mark.parametrize("mode", ["testnet", "live"])
async def test_an_unreleased_toolkit_build_is_refused_where_positions_are_kept(root, mode) -> None:
    """Before anything is built, taken or made."""
    spec = _of(mode)
    strategy, host = _InBetween(spec), _host(root)
    with pytest.raises(EngineDeploymentRefused) as refused:
        await _deploy(host, spec, strategy)
    assert refused.value.reason_code == "strategy_toolkit_without_checkpoints"
    assert strategy.told == []
    assert FakeBuilder.instances == [] and host._active_nodes == {}
    assert host._execution_account_partitions == {}
    assert list(root.iterdir()) == []


async def test_an_unreleased_toolkit_build_still_runs_in_the_sandbox(root) -> None:
    spec = _of("sandbox")
    strategy, host = _InBetween(spec), _host(root)
    await _deploy(host, spec, strategy)
    assert strategy.told == [("environment", "sandbox")]
    await host.stop(spec["deployment_instance_id"])


@pytest.mark.parametrize("mode", ["sandbox", "testnet", "live"])
async def test_a_strategy_of_another_kind_is_asked_nothing(root, mode) -> None:
    """It runs as before, and nothing is made or said for it."""
    spec = _of(mode)
    host = _host(root)
    with capture_logs() as events:
        await _deploy(host, spec, _StrategyDouble(spec))
    assert spec["deployment_instance_id"] in host._active_nodes
    assert list(root.iterdir()) == []
    assert not [e for e in events if "checkpoint" in e["event"] or "confirm" in e["event"]]
    await host.stop(spec["deployment_instance_id"])


class _Unmeasured(_Toolkit):
    """A released toolkit whose stop mode needs what was never measured on this venue."""

    def declare_run_environment(self, environment: str) -> None:
        from custos_toolkit_nautilus.adapter.protective_replacement import (
            RunDeclaration,
            VenueCapabilityNotRegistered,
            VenueKey,
        )

        self.told.append(("environment", environment))
        raise VenueCapabilityNotRegistered(
            VenueKey(
                connector="okx_perpetual",
                margin_account=True,
                hedging=False,
                environment=RunDeclaration.of(environment).environment,
            )
        )


@pytest.mark.parametrize("mode", ["testnet", "live"])
async def test_a_stop_mode_unmeasured_on_the_venue_is_refused_before_anything_is_built(
    root, mode
) -> None:
    """For good, and before a node is built, an account taken or a directory made: nothing
    has reached the venue, and what rests there stays as it is."""
    spec = _of(mode)
    strategy, host = _Unmeasured(spec), _host(root)
    with pytest.raises(EngineDeploymentRefused) as refused:
        await _deploy(host, spec, strategy)
    assert refused.value.reason_code == "strategy_venue_capability_not_registered"
    assert "connector=okx_perpetual account=margin mode=one-way" in str(refused.value)
    assert strategy.told == [("environment", mode)], "not started, no directory declared"
    assert FakeBuilder.instances == [] and host._active_nodes == {}
    assert host._execution_account_partitions == {}
    assert list(root.iterdir()) == []


@pytest.mark.parametrize(("mode", "refused"), [("testnet", False), ("live", True)])
async def test_a_strategy_priced_stop_mode_runs_only_where_its_venue_was_measured(
    root, tmp_path, mode, refused
) -> None:
    """The toolkit's own declaration, from its configured connector and position mode:
    measured on the Binance perpetual test venue, not yet on the live one."""
    from tests.toolkit.test_protective_slots_on_engine import _PRICES, _config, _Scripted

    connector = "binance_perpetual"
    config = _config(tmp_path, connector=connector)
    spec = _of(mode, leverage=config.trading.leverage)
    strategy, host = _Scripted(config, {}, _PRICES), _host(root)
    if refused:
        with pytest.raises(EngineDeploymentRefused) as refusal:
            await _deploy(host, spec, strategy)
        assert refusal.value.reason_code == "strategy_venue_capability_not_registered"
        assert f"connector={connector} account=margin mode=one-way run={mode}" in str(refusal.value)
        assert FakeBuilder.instances == [] and host._active_nodes == {}
        assert host._execution_account_partitions == {}
        assert list(root.iterdir()) == []
    else:
        await _deploy(host, spec, strategy)
        assert spec["deployment_instance_id"] in host._active_nodes
        await host.stop(spec["deployment_instance_id"])


def test_the_daemon_hands_its_state_root_to_the_host(root) -> None:
    args = _ns()
    args.production_state_root = root
    assert _build_host(args)._state_root == root
    assert _build_host(_ns())._state_root is None


# ---- the other ways a strategy is run ------------------------------------------------------


def _papertrade(kind: type, mode: str) -> tuple[object, dict]:
    spec = {
        "deployment_instance_id": _INSTANCE,
        "trading_mode": mode,
        "connector": "papertrade",
        "pairs": ["BTC-USD-PERP"],
        "leverage": 5,
    }
    strategy = kind(_of("sandbox"))
    strategy.config = SimpleNamespace(
        trading=SimpleNamespace(connector="papertrade", pairs=["BTC-USD-PERP"], leverage=5),
        external_order_instrument_ids=["BTC-USD-PERP.PAPERTRADE"],
        oms_type=OmsType.HEDGING,
    )
    return strategy, spec


@pytest.mark.parametrize("mode", ["testnet", "live"])
def test_the_platforms_papertrade_opening_declares_the_environment_only(mode) -> None:
    strategy, spec = _papertrade(_Toolkit, mode)
    artifact = SimpleNamespace(activation_id="activation", create_strategy=lambda: strategy)
    assert _require_papertrade_strategy(artifact, spec) is strategy
    assert strategy.told == [("environment", mode)]


@pytest.mark.parametrize("mode", ["testnet", "live"])
def test_the_platforms_papertrade_opening_refuses_the_unreleased_build_too(mode) -> None:
    strategy, spec = _papertrade(_InBetween, mode)
    artifact = SimpleNamespace(activation_id="activation", create_strategy=lambda: strategy)
    with pytest.raises(EngineDeploymentRefused) as refused:
        _require_papertrade_strategy(artifact, spec)
    assert refused.value.reason_code == "strategy_toolkit_without_checkpoints"


def test_a_local_run_is_declared_live_before_its_node_has_the_strategy() -> None:
    """The local host runs only on a venue, so what is held here is its order of calls."""
    source = inspect.getsource(run_local_papertrade)
    declared = source.index("declare_run(")
    assert 'trading_mode="live", state_root=None' in source[declared : declared + 200]
    assert source.index("strategy = activation.strategy") < declared
    assert declared < source.index("node.add_strategy(strategy)")


# ---- the directory -------------------------------------------------------------------------


async def test_a_deployment_again_finds_its_own_directory(root) -> None:
    spec = _of("testnet")
    host = _host(root)
    directory = _directory(root, spec)
    for _ in range(2):
        strategy = _Toolkit(spec)
        await _deploy(host, spec, strategy)
        assert strategy.told[1] == ("directory", directory)
        (directory / "protective-slots.json").touch(mode=0o600)
        await host.stop(spec["deployment_instance_id"])
    assert (directory / "protective-slots.json").exists()


def _loosen(path: Path, mode: int = 0o770) -> None:
    path.chmod(mode)


_UNSAFE = {
    "the root is group-writable": lambda root, leaf: _loosen(root),
    "the state directory is": lambda root, leaf: _loosen(root / "state"),
    "their parent is world-writable": lambda root, leaf: _loosen(leaf.parent, 0o777),
    "its own is": lambda root, leaf: _loosen(leaf),
    "its own is a link": lambda root, leaf: (
        leaf.rename(root / "elsewhere"),
        leaf.symlink_to(root / "elsewhere"),
    ),
    "the state directory is a link": lambda root, leaf: (
        (root / "state").rename(root / "elsewhere"),
        (root / "state").symlink_to(root / "elsewhere"),
    ),
    "its own is a file": lambda root, leaf: (leaf.rmdir(), leaf.touch(mode=0o600)),
    "the checkpoint is group-writable": lambda root, leaf: (
        (leaf / "protective-slots.json").touch(),
        _loosen(leaf / "protective-slots.json", 0o660),
    ),
}


@pytest.mark.parametrize("spoil", _UNSAFE.values(), ids=_UNSAFE)
async def test_a_directory_others_could_change_is_refused_and_left_as_it_is(root, spoil) -> None:
    spec = _of("testnet")
    leaf = _directory(root, spec)
    leaf.mkdir(parents=True, mode=0o700)
    for path in (leaf.parent, leaf.parent.parent):
        path.chmod(0o700)
    spoil(root, leaf)
    before = [(p, p.lstat().st_mode) for p in (root, root / "state", leaf.parent, leaf)]
    strategy, host = _Toolkit(spec), _host(root)
    with pytest.raises(EngineDeploymentRefused) as refused:
        await _deploy(host, spec, strategy)
    assert refused.value.reason_code == "protective_checkpoint_directory_unsafe"
    assert before == [(p, p.lstat().st_mode) for p in (root, root / "state", leaf.parent, leaf)]
    assert FakeBuilder.instances == [] and host._active_nodes == {}


def test_nothing_is_made_under_a_root_others_could_change(root) -> None:
    root.chmod(0o770)
    with pytest.raises(EngineDeploymentRefused):
        prepare_checkpoint_directory(root, _INSTANCE)
    assert list(root.iterdir()) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes everywhere")
def test_a_directory_that_cannot_be_made_is_a_failure_that_may_pass(root) -> None:
    root.chmod(0o500)
    try:
        with pytest.raises(EngineDependencyUnavailable, match="cannot be made"):
            prepare_checkpoint_directory(root, _INSTANCE)
    finally:
        root.chmod(0o700)


@pytest.mark.parametrize(
    "instance",
    ["", "..", "../escape", _INSTANCE.upper(), _INSTANCE.replace("-", ""), f"{{{_INSTANCE}}}"],
)
def test_a_directory_is_named_by_a_canonical_uuid_only(root, instance) -> None:
    with pytest.raises(EngineDeploymentRefused) as refused:
        prepare_checkpoint_directory(root, instance)
    assert refused.value.reason_code == "protective_checkpoint_instance_invalid"
    assert list(root.iterdir()) == []


def test_every_level_made_is_synced_into_its_parent(root, monkeypatch) -> None:
    synced: list[int] = []
    fsync = os.fsync

    def note(descriptor: int) -> None:
        synced.append(os.fstat(descriptor).st_ino)
        fsync(descriptor)

    monkeypatch.setattr(strategy_run_declaration.os, "fsync", note)
    leaf = prepare_checkpoint_directory(root, _INSTANCE)
    parents = (root, root / "state", leaf.parent)
    assert synced == [path.stat().st_ino for path in parents]
    assert UUID(leaf.name) == UUID(_INSTANCE)


@pytest.mark.parametrize("call", ["open", "fsync"])
@pytest.mark.parametrize("level", [0, 1, 2])
def test_a_level_made_and_not_synced_is_synced_by_the_next_attempt(
    root, monkeypatch, call, level
) -> None:
    """It is there by then. Whether its parent was synced after it was made, nothing says."""
    leaf = _directory(root, {"deployment_instance_id": _INSTANCE})
    parents = [root, root / "state", leaf.parent]
    failing, synced = [True], []
    opened, fsync = os.open, os.fsync

    def fails_at_the_level(path) -> bool:
        return failing[0] and Path(path) == parents[level]

    def open_(path, flags, *args, **options):
        if call == "open" and flags & os.O_DIRECTORY and fails_at_the_level(path):
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return opened(path, flags, *args, **options)

    def fsync_(descriptor: int) -> None:
        inode = os.fstat(descriptor).st_ino
        if call == "fsync" and failing[0] and inode == parents[level].stat().st_ino:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        synced.append(inode)
        fsync(descriptor)

    monkeypatch.setattr(strategy_run_declaration.os, "open", open_)
    monkeypatch.setattr(strategy_run_declaration.os, "fsync", fsync_)
    with pytest.raises(EngineDependencyUnavailable, match="cannot be made"):
        prepare_checkpoint_directory(root, _INSTANCE)
    failing[0] = False
    synced.clear()
    assert prepare_checkpoint_directory(root, _INSTANCE) == leaf
    assert synced == [path.stat().st_ino for path in parents]


def _once(monkeypatch, at: Path, code: int) -> None:
    """The next look at ``at`` fails, and only that one."""
    lstat, left = Path.lstat, [True]

    def fails(self: Path):
        if self == at and left:
            left.clear()
            raise OSError(code, os.strerror(code))
        return lstat(self)

    monkeypatch.setattr(Path, "lstat", fails)


@pytest.mark.parametrize("code", [errno.EIO, errno.EACCES, errno.ENOENT], ids=errno.errorcode.get)
@pytest.mark.parametrize("where", ["above the root", "the root", "its own"])
async def test_a_directory_that_could_not_be_looked_at_is_a_failure_that_may_pass(
    root, monkeypatch, where, code
) -> None:
    """Nothing is known to be wrong with it: the next attempt deploys."""
    spec = _of("testnet")
    at = {"above the root": root.parent, "the root": root, "its own": _directory(root, spec)}
    strategy, host = _Toolkit(spec), _host(root)
    _once(monkeypatch, at[where], code)
    with pytest.raises(EngineDependencyUnavailable, match=os.strerror(code)):
        await _deploy(host, spec, strategy)
    assert FakeBuilder.instances == [] and host._active_nodes == {}
    await _deploy(host, spec, _Toolkit(spec))
    await host.stop(spec["deployment_instance_id"])


@pytest.mark.parametrize(
    ("kind", "raised"),
    [
        ("CheckpointDirectoryUnreadable", EngineDependencyUnavailable),
        ("CheckpointDirectoryError", EngineDeploymentRefused),
    ],
)
async def test_what_the_strategy_finds_of_the_directory_is_told_apart_too(
    root, kind, raised
) -> None:
    """It looks again when it is told, right after the host did."""

    class _LooksAgain(_Toolkit):
        def declare_checkpoint_directory(self, path: Path) -> None:
            raise getattr(protective_checkpoint, kind)(path, "a test")

    spec = _of("testnet")
    host = _host(root)
    with pytest.raises(raised, match="a test"):
        await _deploy(host, spec, _LooksAgain(spec))
    assert FakeBuilder.instances == [] and host._active_nodes == {}


async def test_a_state_root_that_is_not_there_is_a_failure_that_may_pass(root) -> None:
    """A volume not mounted yet. It is not made: only what goes under it is."""
    root.rmdir()
    spec = _of("testnet")
    with pytest.raises(EngineDependencyUnavailable, match="cannot be read"):
        await _deploy(_host(root), spec, _Toolkit(spec))
    assert not root.exists()


async def test_a_state_root_behind_a_link_to_nothing_is_refused_for_good(root) -> None:
    """It is not there either, and waiting for it does not make the link a directory."""
    link = root / "volume"
    link.symlink_to(root / "gone", target_is_directory=True)
    spec = _of("testnet")
    with pytest.raises(EngineDeploymentRefused, match="a parent is not a directory") as refused:
        await _deploy(_host(link / "state"), spec, _Toolkit(spec))
    assert refused.value.reason_code == "protective_checkpoint_directory_unsafe"


# ---- the reconciliation --------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["testnet", "live"])
async def test_the_reconciliation_is_confirmed_as_the_start_begins_and_not_before(
    root, mode
) -> None:
    spec = _of(mode)
    strategy, host = _Toolkit(spec), _host(root)
    await _deploy(host, spec, strategy)
    assert ("confirmed", "binance_perpetual") not in strategy.told
    strategy.on_start()  # what the engine calls once it reconciled
    assert strategy.told[2:] == [("confirmed", "binance_perpetual"), ("started",)]
    await host.stop(spec["deployment_instance_id"])


async def test_a_venue_whose_adapter_hides_a_failed_query_is_not_confirmed(root) -> None:
    spec = _of("testnet", connector="binance")
    strategy, host = _Toolkit(spec), _host(root)
    await _deploy(host, spec, strategy)
    strategy.on_start()
    assert strategy.told[2:] == [("started",)]
    await host.stop(spec["deployment_instance_id"])


def test_without_reconciliation_nothing_is_confirmed() -> None:
    strategy = _Toolkit(_of("testnet"))
    confirm_reconciliation_at_start(
        strategy, instance_id=_INSTANCE, connector="binance_perpetual", reconciliation=False
    )
    strategy.on_start()
    assert strategy.told == [("started",)]


def test_a_confirmation_the_strategy_refuses_does_not_stop_its_start() -> None:
    """Unconfirmed is the strict reading, so it goes on without."""

    class _Refuses(_Toolkit):
        def declare_reconciliation_confirmed(self, venue: str) -> None:
            raise RuntimeError("already confirmed for another one")

    strategy = _Refuses(_of("testnet"))
    confirm_reconciliation_at_start(
        strategy, instance_id=_INSTANCE, connector="binance_perpetual", reconciliation=True
    )
    with capture_logs() as events:
        strategy.on_start()
    assert strategy.told == [("started",)]
    assert [e["event"] for e in events] == ["start_up_reconciliation_confirmation_refused"]


class _Native(Strategy):
    """A real strategy that says when the engine started it."""

    def __new__(cls, config: StrategyConfig, told: list):
        return super().__new__(cls, config)

    def __init__(self, config: StrategyConfig, told: list) -> None:
        super().__init__(config)
        self.told = told

    def declare_reconciliation_confirmed(self, venue: str) -> None:
        self.told.append(("confirmed", venue))

    def on_start(self) -> None:
        self.told.append(("started",))


async def test_the_engine_calls_the_start_the_host_wrapped() -> None:
    """On a real LiveNode, whose trader is started after its reconciliation."""
    told: list = []
    strategy = _Native(StrategyConfig(), told)
    confirm_reconciliation_at_start(
        strategy, instance_id=_INSTANCE, connector="binance_perpetual", reconciliation=True
    )
    node = (
        LiveNode.builder("declared", TraderId("CUSTOS-DECLARED"), Environment.LIVE)
        .with_logging(LoggerConfig(bypass_logging=True))
        .with_reconciliation(True)
        .with_timeout_disconnection_secs(1)
        .with_delay_post_stop_secs(0)
        .with_delay_shutdown_secs(0)
        .build()
    )
    node.add_strategy(strategy)
    handle = node.handle()
    run = asyncio.create_task(node.run_async())
    try:
        for _ in range(200):
            if told or run.done():
                break
            await asyncio.sleep(0.01)
    finally:
        handle.stop()
        await run
        node.dispose()
    assert told == [("confirmed", "binance_perpetual"), ("started",)]
