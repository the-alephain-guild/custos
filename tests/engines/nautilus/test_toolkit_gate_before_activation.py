"""On live, a strategy not built against this image is refused before it is activated.

Activation imports the strategy and constructs it once (``activation.py``), so the
refusal has to come first for no strategy code to run. These tests go through the
command runtime, the real activator with a loader that constructs the strategy as
the runtime loader does, the real lifecycle supervisor and the real host.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest

pytest.importorskip("nautilus_trader")

from custos.artifacts.activation import (  # noqa: E402
    ActivatedStrategyProviderV1,
    ArtifactActivationCandidateV1,
    DurableArtifactActivatorV1,
)
from custos.artifacts.runtime import (  # noqa: E402
    ActivatedStrategyArtifact,
    ArtifactRuntimeActivationError,
)
from custos.core.engine_lifecycle import (  # noqa: E402
    EngineLifecycleConfig,
    EngineLifecycleDurableState,
    EngineLifecycleQuarantined,
    EngineLifecycleSupervisor,
)
from custos.core.runner_command_intake import (  # noqa: E402
    CommandDeliveryPolicy,
    CommandIntakeResult,
    CommandIntakeStatus,
    InboundCommandDisposition,
)
from custos.core.runner_command_runtime import (  # noqa: E402
    RunnerCommandRuntimeCoordinator,
    RunnerCommandRuntimeStatus,
)
from custos.engines.nautilus import host as nautilus_host  # noqa: E402
from custos.engines.nautilus.host import NtTradingNodeHost  # noqa: E402
from tests.fixtures.fake_live_node import FakeBuilder, FakeLiveNode, FakeLiveNodeType  # noqa: E402
from tests.fixtures.toolkit_identity import release_artifact, release_bom, running  # noqa: E402
from tests.live_admission_fixture import Admitting
from tests.test_engine_lifecycle import _capability, _Store  # noqa: E402
from tests.test_nt_trading_node_host import _StrategyDouble  # noqa: E402

LABEL = "toolkit-before-activation"
INSTANCE = UUID(str(uuid5(NAMESPACE_URL, f"custos-test-instance:{LABEL}")))
SPEC = UUID(str(uuid5(NAMESPACE_URL, f"custos-test-spec:{LABEL}")))
ENGINE_DIFFERS = release_bom(engine_version="2.0.0rc5+sodex.2")


class _CountedStrategy(_StrategyDouble):
    constructed: list[object] = []

    def __init__(self) -> None:
        super().__init__()
        _CountedStrategy.constructed.append(self)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(nautilus_host, "LiveNode", FakeLiveNodeType)
    _CountedStrategy.constructed.clear()
    FakeLiveNode.instances.clear()
    FakeBuilder.instances.clear()
    yield
    _CountedStrategy.constructed.clear()


class _RuntimeSpec:
    credential_scope = SimpleNamespace(scope_id=UUID(int=1), scope_digest="c" * 64)

    def model_dump(self, *, mode: str) -> dict:
        return {
            "deployment_instance_id": str(INSTANCE),
            "deployment_spec_id": str(SPEC),
            "deployment_spec_digest": "d" * 64,
            "generation": 1,
            "trading_mode": "live",
            "connector": "binance_perpetual",
            "pairs": ["BTC-USDT"],
            "leverage": 3,
            "credential_scope": {"scope_id": str(UUID(int=1)), "scope_digest": "c" * 64},
            "promotion_id": "44444444-4444-4444-8444-444444444444",
            "promotion_evidence_digest": "a" * 64,
        }


class _Command:
    deployment_instance_id = INSTANCE
    deployment_spec_id = SPEC
    deployment_spec_digest = "d" * 64
    generation = 1
    trading_mode = "live"
    lifecycle_state = "running"
    is_development_source = False
    issued_at = "2026-10-22T00:00:00Z"

    def to_runtime_spec(self) -> _RuntimeSpec:
        return _RuntimeSpec()


VERIFIED = SimpleNamespace(command=_Command(), command_fingerprint="b" * 64)


class _Delivery:
    delivered_count = 1
    delivery_id = "delivery-toolkit"
    subject = "subject"
    data = b"command"

    def __init__(self) -> None:
        self.events: list[str] = []

    async def ack(self) -> None:
        self.events.append("ack")

    async def nak(self, delay=None) -> None:
        self.events.append("nak")

    async def term(self) -> None:
        self.events.append("term")

    async def in_progress(self) -> None:
        self.events.append("in_progress")


class _Intake:
    def __init__(self, verified=VERIFIED) -> None:
        self.verified = verified

    async def process(self, delivery):
        return CommandIntakeResult(
            status=CommandIntakeStatus.PREPARED_FOR_APPLY,
            disposition=InboundCommandDisposition.NONE,
            verified=self.verified,
        )


class _Durability:
    async def commit_verified_terminal_outcome(self, **kwargs):
        return SimpleNamespace(committed=True)

    async def check_terminal_outcome_committable(self, **kwargs):
        return None

    async def load_refusal_pending_stop(self, deployment_instance_id):
        return None

    async def record_refusal_pending_stop(self, **kwargs):
        return None

    async def delete_refusal_pending_stop(self, verified):
        return False


class _Resolver:
    def __init__(self, bom: dict) -> None:
        self.bom = bom

    async def resolve(self, verified):
        return SimpleNamespace(
            release_authority=SimpleNamespace(release_bom=self.bom),
            release_statement_bytes=b"statement",
            detached_bundle_path=None,
            member_paths={},
            verified_at=None,
        )


class _ActivationState:
    """The durable activation records, in memory."""

    def __init__(self) -> None:
        self.records: dict[str, dict] = {}

    async def load_artifact_activation(self, *, command, activation_id, **_digests):
        return self.records.get(activation_id)

    async def stage_artifact_activation(self, *, command, activation_id, **_digests):
        self.records[activation_id] = {"state": "staged"}

    async def mark_artifact_activation_active(self, *, command, activation_id):
        self.records[activation_id] = {"state": "active"}

    async def quarantine_artifact_activation(self, *, command, activation_id, reason):
        self.records[activation_id] = {"state": "quarantined", "reason": reason}


class _Loader:
    """Constructs the strategy as the runtime loader does, or fails to import it."""

    def __init__(self, *, import_fails: bool = False) -> None:
        self.import_fails = import_fails
        self.loads = 0

    def load(self, **_entry) -> object:
        self.loads += 1
        if self.import_fails:
            raise ImportError("cannot import name 'Signal' from 'custos_toolkit'")
        return _CountedStrategy()


class _ArtifactRuntime:
    """Prepare as the runtime does, then activate through the real activator."""

    def __init__(self, root: Path, bom: dict) -> None:
        self.root = root
        self.bom = bom
        self.state = _ActivationState()
        self.activator = DurableArtifactActivatorV1(
            state=self.state, activation_parent=root / "activations"
        )

    async def prepare(self, **resolved):
        quarantine = self.root / "quarantine"
        quarantine.mkdir(parents=True, exist_ok=True)
        return SimpleNamespace(
            command=VERIFIED.command,
            activation_id="activation-toolkit",
            release_authority=resolved["release_authority"],
            receipt=SimpleNamespace(
                runner_local_policy_decision=SimpleNamespace(policy_id="policy-1")
            ),
            quarantine_root=quarantine,
            verified_entry_point="example_strategy:build",
            effective_config={},
            execution_context=SimpleNamespace(),
        )

    async def activate(self, prepared, *, loader):
        try:
            materialized = await self.activator.activate(
                ArtifactActivationCandidateV1(
                    command=prepared.command,
                    activation_id=prepared.activation_id,
                    quarantine_root=prepared.quarantine_root,
                    entry_point=prepared.verified_entry_point,
                    effective_config=prepared.effective_config,
                    execution_context=prepared.execution_context,
                    artifact_identity_digest="1" * 64,
                    artifact_authority_digest="2" * 64,
                ),
                loader=loader,
            )
        except RuntimeError as error:
            raise ArtifactRuntimeActivationError(str(error)) from error
        provider = materialized.strategy_provider
        assert isinstance(provider, ActivatedStrategyProviderV1)
        return ActivatedStrategyArtifact(
            prepared=prepared,
            activation_root=materialized.activation_root,
            strategy_provider=provider,
        )


class _Credentials:
    async def resolve(self, verified, credential_scope):
        return {"permission_scope": "trade_no_withdraw", "api_key": "k" * 16}


def _compose(tmp_path: Path, store: _Store, *, bom: dict, loader: _Loader, verified=VERIFIED):
    host = NtTradingNodeHost(runtime_toolkit_identity=running())
    lifecycle = EngineLifecycleSupervisor(
        engine=host,
        state_store=store,
        artifact_capability=_capability(),
        config=EngineLifecycleConfig(readiness_timeout_secs=0.01, restart_budget=3),
        sleep=lambda _delay: _no_sleep(),
        live_admission=Admitting(),
    )
    artifacts = _ArtifactRuntime(tmp_path, bom)
    coordinator = RunnerCommandRuntimeCoordinator(
        intake=_Intake(verified),
        durability=_Durability(),
        release_resolver=_Resolver(bom),
        artifact_runtime=artifacts,  # type: ignore[arg-type]
        entry_point_loader=loader,
        credential_resolver=_Credentials(),
        engine_lifecycle=lifecycle,
        delivery_policy=CommandDeliveryPolicy(in_progress_interval_seconds=0.01),
        capability_binding=lambda verified: None,
        runtime_toolkit_identity=running(),
    )
    return coordinator, artifacts


async def _no_sleep() -> None:
    return None


@pytest.mark.asyncio
async def test_a_first_live_deployment_is_refused_before_any_strategy_code_runs(
    tmp_path: Path,
) -> None:
    store = _Store()
    loader = _Loader()
    coordinator, artifacts = _compose(tmp_path, store, bom=ENGINE_DIFFERS, loader=loader)
    delivery = _Delivery()

    result = await coordinator.process(delivery)

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_QUARANTINED
    assert store.terminal == [("retry_exhausted", "runtime_engine_differs_from_build")]
    assert store.state.restart_count == 0
    assert "restart" not in store.events
    assert _CountedStrategy.constructed == []
    assert loader.loads == 0
    assert artifacts.state.records == {}
    assert FakeBuilder.instances == []
    assert "term" in delivery.events and "ack" not in delivery.events


@pytest.mark.asyncio
async def test_a_live_recovery_is_refused_before_activation_and_keeps_its_restart_count(
    tmp_path: Path,
) -> None:
    """After a runner upgrade the instance was ready; the new image differs from its build.

    The refusal comes before the lifecycle probes the lost engine, so no restart
    is recorded at all and the count stays what it was.
    """

    store = _Store(
        state=EngineLifecycleDurableState(
            desired_status="applied",
            applied_generation=1,
            applied_command_fingerprint=VERIFIED.command_fingerprint,
            engine_handle="handle-before-the-upgrade",
            observed_status="ready",
            restart_count=1,
            quarantine_reason=None,
        )
    )
    loader = _Loader()
    coordinator, _artifacts = _compose(
        tmp_path, store, bom=release_bom(toolkit_wheel_sha256="e" * 64), loader=loader
    )

    with pytest.raises(EngineLifecycleQuarantined, match="runtime_toolkit_differs_from_build"):
        await coordinator.recover(VERIFIED)

    assert store.state.restart_count == 1
    assert "restart" not in store.events
    assert store.terminal == [("retry_exhausted", "runtime_toolkit_differs_from_build")]
    assert _CountedStrategy.constructed == []
    assert loader.loads == 0


@pytest.mark.asyncio
async def test_a_toolkit_too_different_to_import_is_still_refused_as_a_mismatch(
    tmp_path: Path,
) -> None:
    """Had activation run, the import would fail and quarantine the activation instead."""

    store = _Store()
    loader = _Loader(import_fails=True)
    coordinator, artifacts = _compose(
        tmp_path,
        store,
        bom=release_bom(
            toolkit_coordinate="ghcr.io/example/custos-strategy-toolkit@sha256:" + "1" * 64
        ),
        loader=loader,
    )

    result = await coordinator.process(_Delivery())

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_QUARANTINED
    assert store.terminal == [("retry_exhausted", "runtime_toolkit_differs_from_build")]
    assert loader.loads == 0
    assert artifacts.state.records == {}


@pytest.mark.asyncio
async def test_a_live_strategy_built_against_this_image_is_activated(tmp_path: Path) -> None:
    """The gate lets a match through: activation runs and constructs the strategy once."""

    store = _Store()
    loader = _Loader()
    coordinator, artifacts = _compose(tmp_path, store, bom=release_bom(), loader=loader)
    prepared = await artifacts.prepare(release_authority=SimpleNamespace(release_bom=release_bom()))

    await coordinator._refuse_live_toolkit_mismatch("delivery", VERIFIED, prepared)  # noqa: SLF001
    activated = await artifacts.activate(prepared, loader=loader)

    assert store.terminal == []
    assert len(_CountedStrategy.constructed) == 1
    assert activated.create_strategy() is _CountedStrategy.constructed[0]


class _NextCommand(_Command):
    generation = 2


VERIFIED_NEXT = SimpleNamespace(command=_NextCommand(), command_fingerprint="c" * 64)


@pytest.mark.asyncio
async def test_a_live_refusal_ends_the_running_generations_supervision_before_stopping_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Generation 1 runs supervised in this process; generation 2 is refused on live.

    The live entry must take the refusal path that cancels the watcher of the
    running generation before the lifecycle stops its node, or the watcher wakes on
    that stop and acts on an instance that is being quarantined.
    """

    store = _Store()
    loader = _Loader()
    coordinator, _artifacts = _compose(
        tmp_path, store, bom=ENGINE_DIFFERS, loader=loader, verified=VERIFIED_NEXT
    )
    lifecycle = coordinator._engine_lifecycle  # noqa: SLF001
    host = lifecycle._engine  # noqa: SLF001
    running_spec = _RuntimeSpec().model_dump(mode="python")
    credential = {
        "api_key": "k" * 16,
        "api_secret": "s" * 16,
        "permission_scope": "trade_no_withdraw",
    }
    running_artifact = release_artifact(_StrategyDouble, bom=release_bom())
    await host.deploy(running_spec, credential, running_artifact)
    # Generation 1 was started by this process, as lifecycle.apply records it.
    lifecycle._started_here.add(str(INSTANCE))  # noqa: SLF001
    coordinator._start_engine_supervision(  # noqa: SLF001
        delivery_id="delivery-generation-1",
        verified=VERIFIED,
        runtime_spec=running_spec,
        credential=credential,
        artifact=running_artifact,
        artifact_policy_id="policy-1",
    )
    watcher = coordinator._engine_supervisions[INSTANCE]  # noqa: SLF001
    await asyncio.sleep(0)
    assert not watcher.done()

    watched_at_stop: list[bool] = []
    stop = host.stop

    async def recording_stop(instance: str):
        watched_at_stop.append(not watcher.done())
        return await stop(instance)

    monkeypatch.setattr(host, "stop", recording_stop)

    result = await coordinator.process(_Delivery())

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_QUARANTINED
    assert watched_at_stop == [False]
    assert watcher.cancelled()
    assert store.terminal == [("retry_exhausted", "runtime_engine_differs_from_build")]
    assert loader.loads == 0
    assert host.node_holder() is None
