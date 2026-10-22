"""A strategy runs on live only on the toolkit and engine it was built against.

The host judges the strategy's build identity against its image before the
strategy is built. Live refuses anything but consistent, finally; testnet and
sandbox deploy, warn locally and sign one runtime log per deployment.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest
import structlog

pytest.importorskip("nautilus_trader")

from custos.core.engine_protocol import EngineDeploymentRefused  # noqa: E402
from custos.engines.nautilus import host as nautilus_host  # noqa: E402
from custos.engines.nautilus.host import NtTradingNodeHost  # noqa: E402
from tests.fixtures.fake_live_node import FakeBuilder, FakeLiveNode, FakeLiveNodeType  # noqa: E402
from tests.fixtures.toolkit_identity import (  # noqa: E402
    RC,
    development_artifact,
    release_artifact,
    release_bom,
    running,
)
from tests.test_nt_trading_node_host import (  # noqa: E402
    _fact_spec,
    _FactCapabilityReceipt,
    _FactEmitterStub,
    _StrategyDouble,
)

SECRET_KEY = "fake-api-key-that-must-not-leak-0001"
SECRET = "fake-api-secret-that-must-not-leak-0002"
PASSPHRASE = "fake-passphrase-that-must-not-leak-0003"


def _credential() -> dict:
    return {
        "api_key": SECRET_KEY,
        "api_secret": SECRET,
        "passphrase": PASSPHRASE,
        "permission_scope": "trade_no_withdraw",
    }


def _live_spec(label: str) -> dict:
    return _fact_spec(
        label,
        "binance_perpetual",
        trading_mode="live",
        promotion_id="44444444-4444-4444-8444-444444444444",
        promotion_evidence_digest="a" * 64,
    )


@dataclass
class _RuntimeLogs:
    emitted: list[dict] = field(default_factory=list)

    async def emit(self, authority, **event) -> None:
        self.emitted.append({"authority": authority, **event})


def _host(logs: _RuntimeLogs | None = None, **runtime: object) -> NtTradingNodeHost:
    host = NtTradingNodeHost(
        tenant_id="tenant-a",
        runner_fact_emitter=_FactEmitterStub(),
        capability_receipt=_FactCapabilityReceipt(),
        runtime_toolkit_identity=running(**runtime),
    )
    if logs is not None:
        host._runtime_logs = logs  # noqa: SLF001
    return host


@pytest.fixture(autouse=True)
def _fake_nodes(monkeypatch):
    monkeypatch.setattr(nautilus_host, "LiveNode", FakeLiveNodeType)
    FakeLiveNode.instances.clear()
    FakeBuilder.instances.clear()
    yield
    FakeLiveNode.instances.clear()
    FakeBuilder.instances.clear()


def _strategy_for(spec: dict):
    return lambda: _StrategyDouble(spec)


# FM-19-6 and FM-19-11: live refuses before the strategy or a node exists.


@pytest.mark.parametrize(
    ("bom", "runtime", "reason"),
    [
        (release_bom(toolkit_wheel_sha256="e" * 64), {}, "runtime_toolkit_differs_from_build"),
        (
            release_bom(engine_version="2.0.0rc5+sodex.2"),
            {},
            "runtime_engine_differs_from_build",
        ),
        (
            release_bom(),
            {"trusted": False, "candidate_version": None},
            "runtime_toolkit_source_build",
        ),
        ({"engine_version": "2.0.0rc5+sodex.3"}, {}, "build_toolkit_unreadable"),
    ],
)
@pytest.mark.asyncio
async def test_live_refuses_a_strategy_not_built_against_this_image(
    bom: dict, runtime: dict, reason: str
) -> None:
    host = _host(**runtime)
    spec = _live_spec(f"live-{reason}")
    artifact = release_artifact(_strategy_for(spec), bom=bom)

    with structlog.testing.capture_logs() as logs:
        with pytest.raises(EngineDeploymentRefused) as refused:
            await host.deploy(spec, _credential(), artifact)

    assert refused.value.reason_code == reason
    assert artifact.strategy_provider.created == []
    assert FakeBuilder.instances == []
    assert FakeLiveNode.instances == []
    assert host._active_nodes == {}  # noqa: SLF001
    text = str(refused.value) + repr(logs)
    for secret in (SECRET_KEY, SECRET, PASSPHRASE):
        assert secret not in text


# FM-19-7: a consistent live deployment is neither refused nor reported.


@pytest.mark.asyncio
async def test_live_deploys_a_strategy_built_against_this_image_without_a_warning() -> None:
    logs = _RuntimeLogs()
    host = _host(logs)
    spec = _live_spec("live-consistent")
    artifact = release_artifact(_strategy_for(spec))

    with structlog.testing.capture_logs() as local:
        await host.deploy(spec, _credential(), artifact)
    try:
        assert len(artifact.strategy_provider.created) == 1
        assert "runtime_toolkit_differs" not in [event["event"] for event in local]
        assert logs.emitted == []
    finally:
        await host.stop(spec["deployment_instance_id"])


# FM-19-8 and FM-19-11: testnet deploys, warns once and signs once per deployment.


@pytest.mark.asyncio
async def test_testnet_deploys_and_signs_one_warning_per_deployment() -> None:
    logs = _RuntimeLogs()
    spec = _fact_spec("testnet-differs", "binance_perpetual", trading_mode="testnet")
    instance = spec["deployment_instance_id"]
    artifact = release_artifact(_strategy_for(spec), bom=release_bom(toolkit_wheel_sha256="e" * 64))
    host = _host(logs)

    with structlog.testing.capture_logs() as local:
        await host.deploy(spec, _credential(), artifact)
    try:
        for _ in range(5):
            await host.get_engine_status(instance)
        assert len(logs.emitted) == 1
    finally:
        await host.stop(instance)
    warnings = [event for event in local if event["event"] == "runtime_toolkit_differs"]
    assert len(warnings) == 1
    assert warnings[0]["log_level"] == "warning"

    # A runner restart: a new process recovers the instance and deploys it again.
    recovered = _host(logs)
    await recovered.deploy(spec, _credential(), artifact)
    try:
        assert len(logs.emitted) == 2
    finally:
        await recovered.stop(instance)

    first, second = logs.emitted
    assert first["level"] == "WARN"
    assert first["component"] == "custos.runtime"
    assert first["message"] == "runtime_toolkit_differs"
    assert first["structured_fields"] == {
        "state": "differs",
        "mismatches": ["toolkit_wheel"],
        "build_channel": "release",
        "build_toolkit_manifest": "9" * 12,
        "build_toolkit_version": None,
        "build_engine_version": "2.0.0rc5+sodex.3",
        "runtime_candidate_version": RC,
        "runtime_toolkit_manifest": "9" * 12,
        "runtime_engine_version": "2.0.0rc5+sodex.3",
    }
    assert str(first["authority"].deployment_instance_id) == instance
    # A recovery is a second log, not a replay the outbox would collapse into the first.
    assert first["correlation_id"] != second["correlation_id"]
    text = repr(logs.emitted) + repr(local)
    for secret in (SECRET_KEY, SECRET, PASSPHRASE):
        assert secret not in text


# FM-19-9: a sandbox development snapshot pinned to another engine warns, never refuses.


@pytest.mark.asyncio
async def test_a_development_snapshot_on_another_engine_deploys_and_warns(tmp_path: Path) -> None:
    logs = _RuntimeLogs()
    spec = _fact_spec("sandbox-development", "binance_perpetual", trading_mode="sandbox")
    artifact = development_artifact(
        _strategy_for(spec), tmp_path / "activation", engine="2.0.0rc5+sodex.1"
    )
    host = _host(logs, trusted=False, candidate_version=None)

    await host.deploy(spec, _credential(), artifact)
    try:
        assert len(artifact.strategy_provider.created) == 1
        (signed,) = logs.emitted
        fields = signed["structured_fields"]
        assert fields["build_channel"] == "development"
        assert "engine" in fields["mismatches"]
        assert fields["build_engine_version"] == "2.0.0rc5+sodex.1"
        assert fields["runtime_engine_version"] == "2.0.0rc5+sodex.3"
    finally:
        await host.stop(spec["deployment_instance_id"])


# FM-19-6b: under the lifecycle, the refusal is final and adds no restart of its own.


def _lifecycle(host: NtTradingNodeHost, store, slept: list[float]):
    from custos.core.engine_lifecycle import EngineLifecycleConfig, EngineLifecycleSupervisor
    from tests.test_engine_lifecycle import _capability

    async def record_sleep(delay: float) -> None:
        slept.append(delay)

    return EngineLifecycleSupervisor(
        engine=host,
        state_store=store,
        artifact_capability=_capability(),
        config=EngineLifecycleConfig(
            readiness_timeout_secs=0.01, restart_budget=3, live_execution_enabled=True
        ),
        sleep=record_sleep,
    )


def _verified_live(spec: dict):
    from types import SimpleNamespace
    from uuid import UUID

    return SimpleNamespace(
        command=SimpleNamespace(
            deployment_instance_id=UUID(spec["deployment_instance_id"]),
            deployment_spec_id=UUID(spec["deployment_spec_id"]),
            deployment_spec_digest=spec["deployment_spec_digest"],
            generation=1,
            trading_mode="live",
            lifecycle_state="running",
        ),
        command_fingerprint="b" * 64,
    )


@pytest.mark.asyncio
async def test_a_first_live_deployment_refused_by_the_toolkit_gate_spends_no_restart() -> None:
    from custos.core.engine_lifecycle import EngineLifecycleQuarantined
    from tests.test_engine_lifecycle import _Store

    host = _host()
    spec = _live_spec("lifecycle-first")
    artifact = release_artifact(
        _strategy_for(spec), bom=release_bom(engine_version="2.0.0rc5+sodex.2")
    )
    store = _Store()
    slept: list[float] = []

    with pytest.raises(EngineLifecycleQuarantined, match="runtime_engine_differs_from_build"):
        await _lifecycle(host, store, slept).apply(
            delivery_id="delivery-first",
            verified=_verified_live(spec),
            runtime_spec=spec,
            credential=_credential(),
            artifact=artifact,
        )

    assert store.state.restart_count == 0
    assert "restart" not in store.events
    assert slept == []
    assert artifact.strategy_provider.created == []
    assert store.terminal == [("retry_exhausted", "runtime_engine_differs_from_build")]


@pytest.mark.asyncio
async def test_a_live_recovery_refused_by_the_toolkit_gate_adds_only_the_recovery_restart() -> None:
    """After a runner upgrade the instance was ready, and its engine is gone.

    The recovery records engine_missing_after_restart once before it deploys; the
    gate then refuses, and that refusal must not record a second restart.
    """
    from custos.core.engine_lifecycle import (
        EngineLifecycleDurableState,
        EngineLifecycleQuarantined,
    )
    from tests.test_engine_lifecycle import _Store

    host = _host()
    spec = _live_spec("lifecycle-recovery")
    verified = _verified_live(spec)
    store = _Store(
        state=EngineLifecycleDurableState(
            desired_status="applied",
            applied_generation=1,
            applied_command_fingerprint=verified.command_fingerprint,
            engine_handle="handle-before-the-upgrade",
            observed_status="ready",
            restart_count=1,
            quarantine_reason=None,
        )
    )
    artifact = release_artifact(_strategy_for(spec), bom=release_bom(toolkit_wheel_sha256="e" * 64))
    slept: list[float] = []

    with pytest.raises(EngineLifecycleQuarantined, match="runtime_toolkit_differs_from_build"):
        await _lifecycle(host, store, slept).apply(
            delivery_id="startup-recovery",
            verified=verified,
            runtime_spec=spec,
            credential=_credential(),
            artifact=artifact,
        )

    assert store.state.restart_count == 2
    assert store.events.count("restart") == 1
    assert slept == []
    assert artifact.strategy_provider.created == []
    assert store.terminal == [("retry_exhausted", "runtime_toolkit_differs_from_build")]
