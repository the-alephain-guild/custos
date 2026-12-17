"""The engine host's judgement: live refuses again, testnet and sandbox warn.

On live the command runtime refuses a mismatch before the artifact is activated
(see ``test_toolkit_gate_before_activation.py``). The host judges the same build
identity against its image once more before it builds a node: live refuses there
too, finally; testnet and sandbox deploy, warn locally and sign one runtime log
per deployment.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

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
    attempts: list[dict] = field(default_factory=list)
    failures: int = 0

    async def emit(self, authority, **event) -> None:
        self.attempts.append(event)
        if self.failures:
            self.failures -= 1
            raise OSError("outbox unavailable")
        self.emitted.append({"authority": authority, **event})


async def _valuation(host: NtTradingNodeHost, instance: str) -> None:
    """One valuation cycle of the fact producer; the fake node may not value."""

    try:
        await host.runner_fact_risk_snapshot(instance, "USDT")
    except RuntimeError:
        pass


def _hold_signed_view(host: NtTradingNodeHost, spec: dict) -> None:
    """The signed fact context a signed deploy would hold for this instance.

    A signed host deploys only behind a durable platform opening gate for the
    command's own authority, which these tests have no reason to fabricate. As the
    unpriced dust tests do, the host here is unsigned and holds the one thing the
    toolkit log reads: the instance's fact context, with its stream and instance.
    """

    instance = spec["deployment_instance_id"]
    authority = SimpleNamespace(
        stream_key=f"tenant-a:{spec['trading_mode']}:{instance}",
        deployment_instance_id=UUID(instance),
    )
    host._runner_fact_contexts[instance] = (  # noqa: SLF001
        SimpleNamespace(authority=authority),
        None,
    )


def _host(logs: object | None = None, **runtime: object) -> NtTradingNodeHost:
    host = NtTradingNodeHost(runtime_toolkit_identity=running(**runtime))
    if logs is not None:
        host._runtime_logs = logs  # noqa: SLF001
        deploy = host.deploy

        async def deploy_with_signed_view(spec: dict, credential: dict, artifact: object):
            _hold_signed_view(host, spec)
            return await deploy(spec, credential, artifact)

        host.deploy = deploy_with_signed_view  # type: ignore[method-assign]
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


# Live refuses before the strategy or a node exists.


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
    assert artifact.strategy_provider.handed_out == 0
    assert FakeBuilder.instances == []
    assert FakeLiveNode.instances == []
    assert host._active_nodes == {}  # noqa: SLF001
    text = str(refused.value) + repr(logs)
    for secret in (SECRET_KEY, SECRET, PASSPHRASE):
        assert secret not in text


# A consistent live deployment is neither refused nor reported.


@pytest.mark.asyncio
async def test_live_deploys_a_strategy_built_against_this_image_without_a_warning() -> None:
    logs = _RuntimeLogs()
    host = _host(logs)
    spec = _live_spec("live-consistent")
    artifact = release_artifact(_strategy_for(spec))

    with structlog.testing.capture_logs() as local:
        await host.deploy(spec, _credential(), artifact)
    try:
        assert artifact.strategy_provider.handed_out == 1
        assert "runtime_toolkit_differs" not in [event["event"] for event in local]
        assert logs.emitted == []
    finally:
        await host.stop(spec["deployment_instance_id"])


# Testnet deploys, warns once and signs once per deployment.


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
            await _valuation(host, instance)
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


# A sandbox development snapshot pinned to another engine warns, never refuses.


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
        assert artifact.strategy_provider.handed_out == 1
        (signed,) = logs.emitted
        fields = signed["structured_fields"]
        assert fields["build_channel"] == "development"
        assert "engine" in fields["mismatches"]
        assert fields["build_engine_version"] == "2.0.0rc5+sodex.1"
        assert fields["runtime_engine_version"] == "2.0.0rc5+sodex.3"
    finally:
        await host.stop(spec["deployment_instance_id"])


@pytest.mark.asyncio
async def test_a_toolkit_log_that_fails_to_sign_is_signed_on_the_next_valuation() -> None:
    """As the unpriced dust log: kept pending, asked again, the same event when it lands."""

    logs = _RuntimeLogs(failures=1)
    spec = _fact_spec("testnet-sign-retry", "binance_perpetual", trading_mode="testnet")
    instance = spec["deployment_instance_id"]
    artifact = release_artifact(
        _strategy_for(spec), bom=release_bom(engine_version="2.0.0rc5+sodex.2")
    )
    host = _host(logs)

    with structlog.testing.capture_logs() as local:
        await host.deploy(spec, _credential(), artifact)
    try:
        assert logs.emitted == []
        assert "runtime_toolkit_differs_fact_failed" in [event["event"] for event in local]
        await _valuation(host, instance)
        await _valuation(host, instance)
    finally:
        await host.stop(instance)

    assert len(logs.emitted) == 1
    assert len(logs.attempts) == 2
    # The retry is the same deployment's log: same correlation, so the same event id.
    assert logs.attempts[0]["correlation_id"] == logs.attempts[1]["correlation_id"]


class _ScriptedLogs:
    """Each emit follows the next step: fail, succeed, or wait for an event and succeed."""

    def __init__(self, *script) -> None:
        self.script = list(script)
        self.attempts: list[dict] = []
        self.emitted: list[dict] = []

    async def emit(self, authority, **event) -> None:
        self.attempts.append(event)
        step = self.script.pop(0)
        if step == "fail":
            raise OSError("outbox unavailable")
        if isinstance(step, asyncio.Event):
            await step.wait()
        self.emitted.append(event)


@pytest.mark.asyncio
async def test_a_late_retry_of_an_earlier_deployment_keeps_the_next_deployments_log_pending() -> (
    None
):
    """Retry of deployment 1 waits in the outbox; the instance is redeployed meanwhile.

    Deployment 2's first signing fails, so its log is pending. When deployment 1's
    retry then lands, it must not clear what is pending: that is deployment 2's.
    """

    released = asyncio.Event()
    # Deployment 1 fails, its retry waits, the stop signs it once more and fails,
    # deployment 2 fails, and deployment 2's retry succeeds.
    logs = _ScriptedLogs("fail", released, "fail", "fail", "ok")
    spec = _fact_spec("testnet-sign-race", "binance_perpetual", trading_mode="testnet")
    instance = spec["deployment_instance_id"]
    bom = release_bom(engine_version="2.0.0rc5+sodex.2")
    host = _host(logs)

    await host.deploy(spec, _credential(), release_artifact(_strategy_for(spec), bom=bom))
    late_retry = asyncio.create_task(_valuation(host, instance))
    await asyncio.sleep(0)
    assert len(logs.attempts) == 2  # deployment 1's retry is waiting in the outbox
    await host.stop(instance)
    await host.deploy(spec, _credential(), release_artifact(_strategy_for(spec), bom=bom))
    assert logs.attempts[2]["correlation_id"] == logs.attempts[0]["correlation_id"]
    second_deployment = logs.attempts[3]["correlation_id"]
    released.set()
    await late_retry
    try:
        await _valuation(host, instance)
    finally:
        await host.stop(instance)

    assert [event["correlation_id"] for event in logs.emitted] == [
        logs.attempts[0]["correlation_id"],
        second_deployment,
    ]


@pytest.mark.asyncio
async def test_a_stop_signs_a_pending_toolkit_log_once_more() -> None:
    logs = _ScriptedLogs("fail", "ok")
    spec = _fact_spec("testnet-sign-at-stop", "binance_perpetual", trading_mode="testnet")
    instance = spec["deployment_instance_id"]
    bom = release_bom(engine_version="2.0.0rc5+sodex.2")
    host = _host(logs)
    await host.deploy(spec, _credential(), release_artifact(_strategy_for(spec), bom=bom))

    with structlog.testing.capture_logs() as local:
        await host.stop(instance)

    assert [event["correlation_id"] for event in logs.emitted] == [
        logs.attempts[0]["correlation_id"]
    ]
    assert "runtime_toolkit_differs_unsigned_at_stop" not in [e["event"] for e in local]
    assert instance not in host._unsigned_toolkit_differences  # noqa: SLF001


@pytest.mark.asyncio
async def test_a_toolkit_log_still_unsigned_at_stop_is_recorded_locally_and_dropped() -> None:
    logs = _ScriptedLogs("fail", "fail")
    spec = _fact_spec("testnet-unsigned-at-stop", "binance_perpetual", trading_mode="testnet")
    instance = spec["deployment_instance_id"]
    bom = release_bom(engine_version="2.0.0rc5+sodex.2")
    host = _host(logs)
    await host.deploy(spec, _credential(), release_artifact(_strategy_for(spec), bom=bom))
    attempt = host._unsigned_toolkit_differences[instance][1]  # noqa: SLF001

    with structlog.testing.capture_logs() as local:
        await host.stop(instance)

    assert logs.emitted == []
    (lost,) = [e for e in local if e["event"] == "runtime_toolkit_differs_unsigned_at_stop"]
    assert lost["log_level"] == "error"
    assert lost["deployment_instance_id"] == instance
    assert lost["attempt"] == attempt
    assert lost["state"] == "differs"
    assert lost["mismatches"] == ["engine"]
    assert lost["build_engine_version"] == "2.0.0rc5+sodex.2"
    assert instance not in host._unsigned_toolkit_differences  # noqa: SLF001
    for secret in (SECRET_KEY, SECRET, PASSPHRASE):
        assert secret not in repr(local)


@pytest.mark.asyncio
async def test_a_stuck_outbox_does_not_hold_the_stop_back(monkeypatch) -> None:
    """The stop's extra signing gives up on time; cancels, flatten and stop still run."""

    stuck = asyncio.Event()  # never set: the outbox write never returns
    logs = _ScriptedLogs("fail", stuck, stuck)
    spec = _fact_spec("testnet-stuck-outbox", "binance_perpetual", trading_mode="testnet")
    instance = spec["deployment_instance_id"]
    bom = release_bom(engine_version="2.0.0rc5+sodex.2")
    host = _host(logs)
    host._stop_sign_timeout_secs = 0.05  # noqa: SLF001
    await host.deploy(spec, _credential(), release_artifact(_strategy_for(spec), bom=bom))
    handle = host._active_nodes[instance].handle  # noqa: SLF001
    policies: list[str] = []
    apply_policy = host._apply_shutdown_policy  # noqa: SLF001

    async def recording_policy(deployment_instance_id, runtime, policy):
        policies.append(deployment_instance_id)
        return await apply_policy(deployment_instance_id, runtime, policy)

    monkeypatch.setattr(host, "_apply_shutdown_policy", recording_policy)

    with structlog.testing.capture_logs() as local:
        await asyncio.wait_for(host.stop(instance), timeout=5)

    assert policies == [instance]
    assert handle.stop_requests == 1
    assert instance not in host._active_nodes  # noqa: SLF001
    assert logs.emitted == []
    assert "runtime_toolkit_differs_unsigned_at_stop" in [event["event"] for event in local]
