from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from uuid import UUID

import pytest

from custos.artifacts.runtime import ArtifactRuntimeCapabilityV1
from custos.core.engine_lifecycle import (
    EngineLifecycleBlocked,
    EngineLifecycleConfig,
    EngineLifecycleDurableState,
    EngineLifecycleQuarantined,
    EngineLifecycleSupervisor,
)
from custos.core.engine_protocol import (
    EngineDependencyUnavailable,
    EngineDeploymentRefused,
    EngineLifecycleAuthority,
    EngineReadinessChecks,
    EngineReadyReceipt,
    EngineTerminalEvent,
)
from tests.live_admission_fixture import Admitting

INSTANCE = UUID("20000000-0000-4000-8000-000000000002")
SPEC = UUID("30000000-0000-4000-8000-000000000003")
DIGEST = "a" * 64


def _verified(
    *,
    mode: str = "sandbox",
    generation: int = 1,
    lifecycle_state: str = "running",
):
    command = SimpleNamespace(
        deployment_instance_id=INSTANCE,
        deployment_spec_id=SPEC,
        deployment_spec_digest=DIGEST,
        generation=generation,
        trading_mode=mode,
        lifecycle_state=lifecycle_state,
    )
    return SimpleNamespace(command=command, command_fingerprint="b" * 64)


def _authority(verified=None) -> EngineLifecycleAuthority:
    value = verified or _verified()
    return EngineLifecycleAuthority.from_verified_command(value)


def _ready(verified=None) -> EngineReadyReceipt:
    return EngineReadyReceipt.from_authority(
        _authority(verified),
        checks=EngineReadinessChecks.all_ready(),
        ready_at_ns=1,
    )


@dataclass
class _Store:
    state: EngineLifecycleDurableState = field(
        default_factory=lambda: EngineLifecycleDurableState(
            desired_status="pending",
            applied_generation=None,
            applied_command_fingerprint=None,
            engine_handle=None,
            observed_status=None,
            restart_count=0,
            quarantine_reason=None,
        )
    )
    events: list[str] = field(default_factory=list)
    terminal: list[tuple[str, str]] = field(default_factory=list)

    async def load_released_generation(self, _instance):
        return None

    async def load_engine_lifecycle_state(self, verified):
        self.events.append("load_state")
        return self.state

    async def record_in_progress_lease(self, **kwargs):
        self.events.append("lease")

    async def record_engine_restart(self, **kwargs):
        self.events.append("restart")
        self.state = EngineLifecycleDurableState(
            desired_status=self.state.desired_status,
            applied_generation=self.state.applied_generation,
            applied_command_fingerprint=self.state.applied_command_fingerprint,
            engine_handle=self.state.engine_handle,
            observed_status=self.state.observed_status,
            restart_count=self.state.restart_count + 1,
            quarantine_reason=None,
        )
        return self.state.restart_count

    async def commit_applied_and_enqueue_lifecycle(self, **kwargs):
        self.events.append("commit_ready")
        verified = kwargs["verified"]
        self.state = EngineLifecycleDurableState(
            desired_status="applied",
            applied_generation=verified.command.generation,
            applied_command_fingerprint=verified.command_fingerprint,
            engine_handle=kwargs["engine_handle"],
            observed_status=kwargs["observed_status"],
            restart_count=self.state.restart_count,
            quarantine_reason=None,
        )

    async def commit_recovered_engine_ready(self, **kwargs):
        self.events.append("commit_recovered_ready")
        verified = kwargs["verified"]
        self.state = EngineLifecycleDurableState(
            desired_status="applied",
            applied_generation=verified.command.generation,
            applied_command_fingerprint=verified.command_fingerprint,
            engine_handle=kwargs["engine_handle"],
            observed_status=kwargs["observed_status"],
            restart_count=self.state.restart_count,
            quarantine_reason=None,
        )

    async def commit_verified_command_outcome_and_enqueue_fact(self, **kwargs):
        self.events.append("commit_terminal")
        self.terminal.append((kwargs["outcome"], kwargs["reason_code"]))
        self.state = EngineLifecycleDurableState(
            desired_status="quarantined",
            applied_generation=self.state.applied_generation,
            applied_command_fingerprint=self.state.applied_command_fingerprint,
            engine_handle=self.state.engine_handle,
            observed_status="quarantined",
            restart_count=self.state.restart_count,
            quarantine_reason=kwargs["reason_code"],
        )


@dataclass
class _Engine:
    ready_results: list[object]
    terminal_events: list[EngineTerminalEvent] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    deploy_calls: int = 0
    stop_calls: int = 0

    async def deploy(self, spec: dict, credential: dict, artifact: object) -> str:
        self.deploy_calls += 1
        self.events.append("deploy")
        return f"handle-{self.deploy_calls}"

    async def reconfigure(self, spec: dict) -> None:
        return None

    async def stop(self, deployment_instance_id: str) -> None:
        self.stop_calls += 1
        self.events.append("stop")

    def supports_trading_mode(self, mode: str) -> bool:
        return mode == "sandbox"

    def supports_venue(self, venue: str, mode: str) -> bool:
        return True

    async def get_open_notional(self, deployment_instance_id: str):
        raise NotImplementedError

    async def check_engine_connected(self, deployment_instance_id: str):
        raise NotImplementedError

    async def flatten_positions(self, deployment_instance_id: str, reason: str) -> None:
        raise NotImplementedError

    async def get_positions(self, deployment_instance_id: str):
        return []

    async def get_orders(self, deployment_instance_id: str):
        return []

    async def get_engine_status(self, deployment_instance_id: str):
        raise NotImplementedError

    async def wait_ready(
        self,
        authority: EngineLifecycleAuthority,
        *,
        timeout_secs: float,
    ) -> EngineReadyReceipt:
        self.events.append("wait_ready")
        result = self.ready_results.pop(0)
        if isinstance(result, BaseException):
            raise result
        assert isinstance(result, EngineReadyReceipt)
        return result

    async def wait_terminal(self, authority: EngineLifecycleAuthority) -> EngineTerminalEvent:
        self.events.append("wait_terminal")
        return self.terminal_events.pop(0)


@dataclass(frozen=True, slots=True)
class _Artifact:
    activation_id: str = "activation-1"
    strategy: object = field(default_factory=object)


def _capability(*, ready: bool = True) -> ArtifactRuntimeCapabilityV1:
    if not ready:
        return ArtifactRuntimeCapabilityV1.blocked("StrategyRelease resolver is not composed")
    return ArtifactRuntimeCapabilityV1.production_ready()


def _supervisor(
    store: _Store,
    engine: _Engine,
    *,
    capability: ArtifactRuntimeCapabilityV1 | None = None,
    restart_budget: int = 2,
) -> EngineLifecycleSupervisor:
    async def no_sleep(_delay: float) -> None:
        return None

    return EngineLifecycleSupervisor(
        engine=engine,
        state_store=store,
        artifact_capability=capability or _capability(),
        config=EngineLifecycleConfig(
            readiness_timeout_secs=0.01,
            restart_budget=restart_budget,
            restart_backoff_initial_secs=0.001,
            restart_backoff_max_secs=0.01,
        ),
        sleep=no_sleep,
        clock_ns=lambda: 10,
    )


def test_default_readiness_budget_outlives_the_engine_connection_deadline() -> None:
    assert EngineLifecycleConfig().readiness_timeout_secs > 60.0


@pytest.mark.asyncio
async def test_ready_is_typed_and_committed_after_engine_readiness() -> None:
    verified = _verified()
    store = _Store()
    engine = _Engine([_ready(verified)])
    receipt = await _supervisor(store, engine).apply(
        delivery_id="delivery-1",
        verified=verified,
        runtime_spec={"trading_mode": "sandbox", "connector": "binance"},
        credential={},
        artifact=_Artifact(),
    )

    assert receipt.deployment_instance_id == INSTANCE
    assert engine.events == ["deploy", "wait_ready"]
    assert store.events == ["load_state", "lease", "commit_ready"]


@pytest.mark.asyncio
async def test_restart_replay_probes_ready_without_duplicate_deploy() -> None:
    verified = _verified()
    store = _Store(
        state=EngineLifecycleDurableState(
            desired_status="applied",
            applied_generation=1,
            applied_command_fingerprint=verified.command_fingerprint,
            engine_handle="existing-handle",
            observed_status="ready",
            restart_count=0,
            quarantine_reason=None,
        )
    )
    engine = _Engine([_ready(verified)])

    await _supervisor(store, engine).apply(
        delivery_id="redelivery",
        verified=verified,
        runtime_spec={"trading_mode": "sandbox", "connector": "binance"},
        credential={},
        artifact=_Artifact(),
    )

    assert engine.deploy_calls == 0
    assert engine.events == ["wait_ready"]
    assert store.events == ["load_state"]


@pytest.mark.asyncio
async def test_process_restart_rebuilds_engine_without_duplicate_applied_fact() -> None:
    verified = _verified()
    store = _Store(
        state=EngineLifecycleDurableState(
            desired_status="applied",
            applied_generation=1,
            applied_command_fingerprint=verified.command_fingerprint,
            engine_handle="lost-process-handle",
            observed_status="ready",
            restart_count=0,
            quarantine_reason=None,
        )
    )
    engine = _Engine([RuntimeError("engine process is absent"), _ready(verified)])

    await _supervisor(store, engine).apply(
        delivery_id="startup-recovery",
        verified=verified,
        runtime_spec={"trading_mode": "sandbox", "connector": "binance"},
        credential={},
        artifact=_Artifact(),
    )

    assert engine.events == ["wait_ready", "stop", "deploy", "wait_ready"]
    assert store.events == [
        "load_state",
        "restart",
        "lease",
        "commit_recovered_ready",
    ]
    assert store.state.restart_count == 1
    assert store.state.engine_handle == "handle-1"


@pytest.mark.asyncio
async def test_new_running_generation_stops_old_engine_before_deploy() -> None:
    prior = _verified()
    verified = _verified(generation=2)
    store = _Store(
        state=EngineLifecycleDurableState(
            desired_status="pending",
            applied_generation=1,
            applied_command_fingerprint=prior.command_fingerprint,
            engine_handle="old-handle",
            observed_status="ready",
            restart_count=0,
            quarantine_reason=None,
        )
    )
    engine = _Engine([_ready(verified)])

    await _supervisor(store, engine).apply(
        delivery_id="replacement",
        verified=verified,
        runtime_spec={"trading_mode": "sandbox", "connector": "binance"},
        credential={},
        artifact=_Artifact(),
    )

    assert engine.events == ["stop", "deploy", "wait_ready"]
    assert engine.stop_calls == 1
    assert engine.deploy_calls == 1
    assert store.state.applied_generation == 2


@pytest.mark.asyncio
async def test_readiness_timeout_exhausts_durable_budget_and_quarantines() -> None:
    verified = _verified()
    store = _Store()
    engine = _Engine([TimeoutError(), TimeoutError(), TimeoutError()])

    with pytest.raises(EngineLifecycleQuarantined, match="engine_ready_timeout"):
        await _supervisor(store, engine, restart_budget=2).apply(
            delivery_id="delivery-timeout",
            verified=verified,
            runtime_spec={"trading_mode": "sandbox", "connector": "binance"},
            credential={},
            artifact=_Artifact(),
        )

    assert engine.deploy_calls == 3
    assert engine.stop_calls == 3
    assert store.state.restart_count == 2
    assert store.terminal == [("retry_exhausted", "engine_ready_timeout")]


class _EngineThatNeverBecomesReady(_Engine):
    async def wait_ready(
        self,
        authority: EngineLifecycleAuthority,
        *,
        timeout_secs: float,
    ) -> EngineReadyReceipt:
        self.events.append("wait_ready")
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


@pytest.mark.asyncio
async def test_a_start_cancelled_while_waiting_stops_the_engine_it_deployed() -> None:
    # A newer command or a shutdown can cancel a start that is still waiting for
    # the venue. The node it deployed must not be left running without an owner,
    # and the cancellation is not a failed attempt: nothing is recorded for it.
    verified = _verified()
    store = _Store()
    engine = _EngineThatNeverBecomesReady([])

    async def no_sleep(_delay: float) -> None:
        return None

    supervisor = EngineLifecycleSupervisor(
        engine=engine,
        state_store=store,
        artifact_capability=_capability(),
        config=EngineLifecycleConfig(readiness_timeout_secs=30.0, restart_budget=2),
        sleep=no_sleep,
        clock_ns=lambda: 10,
    )
    start = asyncio.create_task(
        supervisor.apply(
            delivery_id="delivery-cancelled",
            verified=verified,
            runtime_spec={"trading_mode": "sandbox", "connector": "binance"},
            credential={},
            artifact=_Artifact(),
        )
    )
    while "wait_ready" not in engine.events:
        await asyncio.sleep(0)

    start.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start

    assert engine.events == ["deploy", "wait_ready", "stop"]
    assert store.state.restart_count == 0
    assert store.terminal == []


@pytest.mark.asyncio
async def test_a_refused_deployment_is_quarantined_without_retrying() -> None:
    # A strategy whose trading scope differs from what the deployment authorizes
    # will differ on every attempt. Retrying only delays the quarantine and runs
    # the backoff against a decision that cannot change.
    verified = _verified()
    store = _Store()
    engine = _Engine([_ready(verified)])

    async def refused(spec: dict, credential: dict, artifact: object) -> str:
        engine.deploy_calls += 1
        engine.events.append("deploy")
        raise EngineDeploymentRefused(
            "strategy_trading_scope_mismatch",
            "strategy trades BTCUSDT-PERP.BINANCE; deployment authorizes BTCUSDT.BINANCE",
        )

    engine.deploy = refused  # type: ignore[method-assign]

    with pytest.raises(EngineLifecycleQuarantined, match="strategy_trading_scope_mismatch"):
        await _supervisor(store, engine, restart_budget=2).apply(
            delivery_id="delivery-refused",
            verified=verified,
            runtime_spec={"trading_mode": "sandbox", "connector": "binance"},
            credential={},
            artifact=_Artifact(),
        )

    assert engine.deploy_calls == 1
    assert store.state.restart_count == 0
    assert store.terminal == [("retry_exhausted", "strategy_trading_scope_mismatch")]


@pytest.mark.asyncio
async def test_missing_runtime_authority_does_not_consume_engine_restart_budget() -> None:
    verified = _verified()
    store = _Store()
    engine = _Engine([_ready(verified)])

    async def dependency_blocked(spec: dict, credential: dict, artifact: object) -> str:
        engine.deploy_calls += 1
        engine.events.append("deploy")
        raise EngineDependencyUnavailable("runner safety policy is not available yet")

    engine.deploy = dependency_blocked  # type: ignore[method-assign]

    with pytest.raises(EngineLifecycleBlocked, match="runner safety policy"):
        await _supervisor(store, engine).apply(
            delivery_id="delivery-policy-pending",
            verified=verified,
            runtime_spec={"trading_mode": "sandbox", "connector": "binance"},
            credential={},
            artifact=_Artifact(),
        )

    assert engine.deploy_calls == 1
    assert engine.events == ["deploy"]
    assert store.state.restart_count == 0
    assert store.terminal == []


@pytest.mark.asyncio
async def test_terminal_and_zombie_events_use_same_durable_quarantine_or_restart_path() -> None:
    verified = _verified()
    authority = _authority(verified)
    store = _Store(
        state=EngineLifecycleDurableState(
            desired_status="applied",
            applied_generation=1,
            applied_command_fingerprint=verified.command_fingerprint,
            engine_handle="handle-1",
            observed_status="ready",
            restart_count=0,
            quarantine_reason=None,
        )
    )
    engine = _Engine(
        [_ready(verified)],
        terminal_events=[
            EngineTerminalEvent.from_authority(
                authority, reason_code="zombie_disconnect", retryable=True
            ),
            EngineTerminalEvent.from_authority(
                authority, reason_code="engine_task_failed", retryable=False
            ),
        ],
    )
    subject = _supervisor(store, engine)

    restarted = await subject.supervise_once(
        delivery_id="delivery-zombie",
        verified=verified,
        runtime_spec={"trading_mode": "sandbox", "connector": "binance"},
        credential={},
        artifact=_Artifact(),
    )
    assert restarted is not None
    assert engine.stop_calls == 1
    assert engine.deploy_calls == 1
    assert "commit_recovered_ready" in store.events
    assert "commit_ready" not in store.events

    with pytest.raises(EngineLifecycleQuarantined, match="engine_task_failed"):
        await subject.supervise_once(
            delivery_id="delivery-terminal",
            verified=verified,
            runtime_spec={"trading_mode": "sandbox", "connector": "binance"},
            credential={},
            artifact=_Artifact(),
        )
    assert store.terminal[-1] == ("retry_exhausted", "engine_task_failed")


@pytest.mark.asyncio
async def test_replaced_desired_generation_retires_old_terminal_watcher_before_stop() -> None:
    verified = _verified()
    authority = _authority(verified)
    store = _Store(
        state=EngineLifecycleDurableState(
            desired_status="applied",
            applied_generation=1,
            applied_command_fingerprint=verified.command_fingerprint,
            engine_handle="old-handle",
            observed_status="ready",
            restart_count=0,
            quarantine_reason=None,
        )
    )
    engine = _Engine(
        [],
        terminal_events=[
            EngineTerminalEvent.from_authority(
                authority,
                reason_code="engine_task_failed",
                retryable=True,
            )
        ],
    )
    original_wait_terminal = engine.wait_terminal

    async def replaced_while_waiting(value):
        event = await original_wait_terminal(value)
        store.state = EngineLifecycleDurableState(
            desired_status="recorded",
            applied_generation=1,
            applied_command_fingerprint=verified.command_fingerprint,
            engine_handle="old-handle",
            observed_status="ready",
            restart_count=0,
            quarantine_reason=None,
        )
        return event

    engine.wait_terminal = replaced_while_waiting  # type: ignore[method-assign]

    result = await _supervisor(store, engine).supervise_once(
        delivery_id="old-generation-watcher",
        verified=verified,
        runtime_spec={"trading_mode": "sandbox", "connector": "binance"},
        credential={},
        artifact=_Artifact(),
    )

    assert result is None
    assert engine.stop_calls == 0
    assert engine.deploy_calls == 0
    assert store.events == ["load_state"]


@pytest.mark.asyncio
async def test_blocked_artifact_capability_and_live_mode_fail_before_engine_action() -> None:
    store = _Store()
    engine = _Engine([_ready()])
    with pytest.raises(EngineLifecycleBlocked, match="artifact runtime capability"):
        await _supervisor(store, engine, capability=_capability(ready=False)).apply(
            delivery_id="blocked",
            verified=_verified(),
            runtime_spec={"trading_mode": "sandbox", "connector": "binance"},
            credential={},
            artifact=_Artifact(),
        )
    with pytest.raises(EngineLifecycleBlocked, match="live"):
        await _supervisor(store, engine).apply(
            delivery_id="live",
            verified=_verified(mode="live"),
            runtime_spec={"trading_mode": "live", "connector": "binance"},
            credential={"permission_scope": "trade_no_withdraw"},
            artifact=_Artifact(),
        )
    assert engine.events == []


@pytest.mark.asyncio
async def test_non_running_generation_stops_without_artifact_deploy() -> None:
    prior = _verified()
    verified = _verified(generation=2, lifecycle_state="paused")
    store = _Store(
        state=EngineLifecycleDurableState(
            desired_status="pending",
            applied_generation=1,
            applied_command_fingerprint=prior.command_fingerprint,
            engine_handle="handle-1",
            observed_status="ready",
            restart_count=0,
            quarantine_reason=None,
        )
    )
    engine = _Engine([])

    await _supervisor(store, engine).apply_non_running(
        delivery_id="pause-delivery",
        verified=verified,
    )

    assert engine.events == ["stop"]
    assert store.events == ["load_state", "lease", "commit_ready"]
    assert store.state.applied_generation == 2
    assert store.state.engine_handle is None
    assert store.state.observed_status == "paused"


@pytest.mark.asyncio
async def test_an_unknown_live_venue_is_refused_before_credential_admission() -> None:
    """Unknown venues fail before credentials; supported venues enforce scope."""
    pytest.importorskip("nautilus_trader")
    from custos.engines.nautilus.host import NtTradingNodeHost

    real = NtTradingNodeHost()

    @dataclass
    class _RealCapabilityEngine(_Engine):
        def supports_trading_mode(self, mode: str) -> bool:
            return real.supports_trading_mode(mode)

        def supports_venue(self, venue: str, mode: str) -> bool:
            return real.supports_venue(venue, mode)

    engine = _RealCapabilityEngine([_ready()])
    with pytest.raises(EngineLifecycleBlocked, match="does not support the signed venue"):
        await _supervisor(_Store(), engine).apply(
            delivery_id="sodex-live",
            verified=_verified(mode="live"),
            runtime_spec={"trading_mode": "live", "connector": "unsupported_perpetual"},
            credential={"permission_scope": "trade_no_withdraw"},
            artifact=_Artifact(),
        )

    with pytest.raises(EngineLifecycleBlocked, match="trade_no_withdraw"):
        await _supervisor(_Store(), engine).apply(
            delivery_id="binance-live",
            verified=_verified(mode="live"),
            runtime_spec={"trading_mode": "live", "connector": "binance_perpetual"},
            credential={"permission_scope": "read_only"},
            artifact=_Artifact(),
        )

    assert engine.events == []


@pytest.mark.asyncio
async def test_sodex_is_admitted_for_sandbox_and_testnet() -> None:
    """The other half of the same allow-list: it is a per-mode table, not a ban."""
    pytest.importorskip("nautilus_trader")
    from custos.engines.nautilus.host import NtTradingNodeHost

    real = NtTradingNodeHost()
    for mode in ("sandbox", "testnet"):
        for connector in ("sodex", "sodex_perpetual"):
            assert real.supports_venue(connector, mode) is True


class _LifecycleStateStore(_Store):
    """Remember the lifecycle state every terminal outcome is signed with."""

    def __init__(self) -> None:
        super().__init__()
        self.terminal_lifecycle_states: list[str] = []

    async def commit_verified_command_outcome_and_enqueue_fact(self, **kwargs):
        self.terminal_lifecycle_states.append(kwargs["lifecycle_state"])
        return await super().commit_verified_command_outcome_and_enqueue_fact(**kwargs)


@pytest.mark.asyncio
async def test_a_start_that_ends_in_quarantine_is_reported_as_stopped() -> None:
    # The command asked for running; what the runner observes after giving up is
    # an instance that is not running, and that is what its lifecycle fact says.
    verified = _verified()
    store = _LifecycleStateStore()
    engine = _Engine([TimeoutError(), TimeoutError()])

    with pytest.raises(EngineLifecycleQuarantined, match="engine_ready_timeout"):
        await _supervisor(store, engine, restart_budget=1).apply(
            delivery_id="delivery-timeout",
            verified=verified,
            runtime_spec={"trading_mode": "sandbox", "connector": "binance"},
            credential={},
            artifact=_Artifact(),
        )

    assert store.terminal_lifecycle_states == ["stopped"]


@pytest.mark.asyncio
async def test_a_recovery_refusal_is_committed_as_stopped_without_touching_the_engine() -> None:
    verified = _verified()
    store = _LifecycleStateStore()
    engine = _Engine([])

    await _supervisor(store, engine).commit_refusal(
        delivery_id="startup-recovery",
        verified=verified,
        reason_code="runtime_capacity_rejected:runner_engine_occupied",
    )

    assert store.terminal == [
        ("retry_exhausted", "runtime_capacity_rejected:runner_engine_occupied")
    ]
    assert store.terminal_lifecycle_states == ["stopped"]
    assert engine.events == []


class _StopBoundaryStore(_Store):
    """Counts every durable call, so the stop path's pre-safety SQLite use is visible."""

    def __init__(self) -> None:
        super().__init__()
        self.stop_commits: list[dict] = []

    async def commit_stop_applied_and_enqueue_terminal(self, **kwargs):
        self.events.append("commit_stop")
        self.stop_commits.append(kwargs)


class _StopBoundaryEngine(_Engine):
    def __init__(self, boundary) -> None:
        super().__init__([])
        self._boundary = boundary

    async def stop_at_boundary(self, deployment_instance_id: str):
        self.events.append("stop_at_boundary")
        self.stop_calls += 1
        return self._boundary


async def test_a_stop_adds_no_durable_call_before_the_engine_stops() -> None:
    from datetime import UTC, datetime

    from custos.core.engine_protocol import EngineStopBoundary

    now = datetime(2026, 10, 14, tzinfo=UTC)
    store = _StopBoundaryStore()
    engine = _StopBoundaryEngine(
        EngineStopBoundary(
            stop_requested_at=now,
            node_was_running=True,
            stopped_gracefully=True,
            run_task_failed=False,
            reaped=True,
            stop_effective_at=now,
            valuation=None,
            valuation_failure="valuation_unavailable",
        )
    )
    verified = _verified(generation=2, lifecycle_state="stopped")
    timeline: list[str] = []
    store.events = timeline
    engine.events = timeline

    await _supervisor(store, engine).apply_non_running(delivery_id="stop", verified=verified)

    # The lifecycle read and the in-progress lease predate this contract; nothing
    # else may touch SQLite before the node is stopped (local stop stays available).
    assert timeline == ["load_state", "lease", "stop_at_boundary", "commit_stop"]
    assert store.stop_commits[0]["causes"] == {"valuation_unavailable"}


async def test_an_engine_without_a_boundary_report_is_valued_as_unavailable() -> None:
    store = _StopBoundaryStore()
    engine = _Engine([])
    verified = _verified(generation=2, lifecycle_state="stopped")

    await _supervisor(store, engine).apply_non_running(delivery_id="stop", verified=verified)

    assert engine.events == ["stop"]
    commit = store.stop_commits[0]
    assert commit["causes"] == {"valuation_unavailable"}
    assert commit["boundary"].reaped is True and commit["boundary"].valuation is None


@pytest.mark.parametrize("lifecycle_state", ["stopped", "paused", "archived"])
@pytest.mark.parametrize("withdrawn", [False, True])
async def test_a_stop_the_order_gate_kept_from_closing_is_tried_again(
    lifecycle_state, withdrawn
) -> None:
    from custos.core.engine_lifecycle import EngineStopIncomplete
    from custos.core.engine_protocol import EngineFlattenNotAdmitted

    class _Shut(_StopBoundaryEngine):
        async def stop_at_boundary(self, deployment_instance_id: str):
            raise EngineFlattenNotAdmitted(
                "awaiting_opening_release",
                protection_withdrawn=withdrawn,
                position_protected=not withdrawn,
            )

    store = _StopBoundaryStore()
    with pytest.raises(EngineStopIncomplete) as incomplete:
        await _supervisor(store, _Shut(None)).apply_non_running(
            delivery_id="stop", verified=_verified(generation=2, lifecycle_state=lifecycle_state)
        )
    assert incomplete.value.reason_code == "flatten_not_admitted"
    assert store.events == ["load_state", "lease"] and store.stop_commits == []


@pytest.mark.parametrize("lifecycle_state", ["stopped", "paused", "archived"])
async def test_a_stop_that_left_positions_uncovered_is_tried_again(lifecycle_state) -> None:
    from custos.core.engine_lifecycle import EngineStopIncomplete
    from custos.core.engine_protocol import EngineStopUnprotected

    class _Uncovered(_StopBoundaryEngine):
        async def stop_at_boundary(self, deployment_instance_id: str):
            raise EngineStopUnprotected()

    store = _StopBoundaryStore()
    with pytest.raises(EngineStopIncomplete) as incomplete:
        await _supervisor(store, _Uncovered(None)).apply_non_running(
            delivery_id="stop", verified=_verified(generation=2, lifecycle_state=lifecycle_state)
        )
    assert incomplete.value.reason_code == "position_unprotected"
    assert incomplete.value.code.value == "position_unprotected"
    assert store.events == ["load_state", "lease"] and store.stop_commits == []


@pytest.mark.parametrize("lifecycle_state", ["stopped", "paused", "archived"])
@pytest.mark.parametrize("ended_uncovered", [True, False])
async def test_a_run_that_ended_while_its_stop_waited_for_cover_fails_later_stops(
    lifecycle_state, ended_uncovered
) -> None:
    """The node is gone and the next stop finds nothing running. While the host remembers
    that a run ended uncovered, that stop is not applied; without the memory it is."""
    from datetime import UTC, datetime

    from custos.core.engine_lifecycle import EngineStopIncomplete
    from custos.core.engine_protocol import EngineStopBoundary

    now = datetime.now(UTC)

    class _Remembers(_StopBoundaryEngine):
        def preserve_unprotected(self, deployment_instance_id: str) -> bool:
            return ended_uncovered

    engine = _Remembers(
        EngineStopBoundary(
            stop_requested_at=now,
            node_was_running=False,
            stopped_gracefully=not ended_uncovered,
            run_task_failed=False,
            reaped=True,
            stop_effective_at=now,
        )
    )
    store = _StopBoundaryStore()
    supervisor = _supervisor(store, engine)
    verified = _verified(generation=2, lifecycle_state=lifecycle_state)
    if ended_uncovered:
        with pytest.raises(EngineStopIncomplete) as incomplete:
            await supervisor.apply_non_running(delivery_id="stop", verified=verified)
        assert incomplete.value.reason_code == "position_unprotected"
        assert not store.stop_commits and "commit_ready" not in store.events
    else:
        await supervisor.apply_non_running(delivery_id="stop", verified=verified)
        assert store.stop_commits or "commit_ready" in store.events


async def test_pause_and_archive_keep_the_plain_applied_commit() -> None:
    store = _StopBoundaryStore()
    engine = _Engine([])

    await _supervisor(store, engine).apply_non_running(
        delivery_id="archive",
        verified=_verified(generation=2, lifecycle_state="archived"),
    )

    assert store.events == ["load_state", "lease", "commit_ready"]
    assert store.stop_commits == []


async def test_replacement_restart_and_quarantine_never_produce_a_terminal_stop() -> None:
    """Only a signed stop ends an instance. A replacement stops the earlier generation
    within its bound, through the engine's unsigned boundary stop, and commits no
    terminal stop for it."""
    from datetime import UTC, datetime

    from custos.core.engine_protocol import EngineStopBoundary

    prior = _verified()
    verified = _verified(generation=2)
    store = _StopBoundaryStore()
    store.state = EngineLifecycleDurableState(
        desired_status="pending",
        applied_generation=1,
        applied_command_fingerprint=prior.command_fingerprint,
        engine_handle="old-handle",
        observed_status="ready",
        restart_count=0,
        quarantine_reason=None,
    )
    now = datetime(2026, 10, 14, tzinfo=UTC)
    engine = _StopBoundaryEngine(
        EngineStopBoundary(
            stop_requested_at=now,
            node_was_running=True,
            stopped_gracefully=True,
            run_task_failed=False,
            reaped=True,
            stop_effective_at=now,
        )
    )
    engine.ready_results = [_ready(verified)]

    await _supervisor(store, engine).apply(
        delivery_id="replacement",
        verified=verified,
        runtime_spec={"trading_mode": "sandbox", "connector": "binance"},
        credential={},
        artifact=_Artifact(),
    )

    assert engine.events == ["stop_at_boundary", "deploy", "wait_ready"]
    assert store.stop_commits == []


# --- the exchange's own reading of a credential's restrictions ---------------

_LIVE_PERPETUAL_SPEC = {
    "trading_mode": "live",
    "connector": "binance_perpetual",
    "promotion_id": "promotion-1",
    "promotion_evidence_digest": "c" * 64,
}
_FAKE_KEY = "fake-lifecycle-api-key-0123456789"
_FAKE_SECRET = "fake-lifecycle-api-secret-9876543210"
_SCOPED_CREDENTIAL = {
    "permission_scope": "trade_no_withdraw",
    "api_key": _FAKE_KEY,
    "api_secret": _FAKE_SECRET,
}
_NOT_COMPOSED = object()


@dataclass
class _RealVenueEngine(_Engine):
    def supports_trading_mode(self, mode: str) -> bool:
        return mode in {"sandbox", "testnet", "live"}


class _RestrictionCheck:
    def __init__(self, outcome=None, error: BaseException | None = None) -> None:
        self.outcome = outcome
        self.error = error
        self.calls: list[tuple[str, str, dict]] = []

    async def __call__(self, connector: str, trading_mode: str, credential):
        self.calls.append((connector, trading_mode, dict(credential)))
        if self.error is not None:
            raise self.error
        return self.outcome


def _restriction_supervisor(
    store: _Store,
    engine: _Engine,
    check: object = _NOT_COMPOSED,
    *,
    sleeps: list[float] | None = None,
    identity: object = None,
    live_admission: object = Admitting(),
) -> EngineLifecycleSupervisor:
    async def same_account(_spec, _credential) -> None:
        return None

    async def no_sleep(delay: float) -> None:
        if sleeps is not None:
            sleeps.append(delay)

    composed = {} if check is _NOT_COMPOSED else {"venue_credential_restrictions": check}
    return EngineLifecycleSupervisor(
        engine=engine,
        state_store=store,
        artifact_capability=_capability(),
        config=EngineLifecycleConfig(
            readiness_timeout_secs=0.01,
            restart_budget=2,
            restart_backoff_initial_secs=0.001,
            restart_backoff_max_secs=0.01,
        ),
        sleep=no_sleep,
        clock_ns=lambda: 10,
        venue_account_identity=None if identity is _NOT_COMPOSED else identity or same_account,
        live_admission=live_admission,
        **composed,
    )


def _restrictions(status: str, reason_code: str = "test_reason"):
    from custos.core.engine_lifecycle import VenueCredentialRestrictions

    return VenueCredentialRestrictions(status=status, reason_code=reason_code)


@pytest.mark.asyncio
@pytest.mark.parametrize("connector", ["binance_perpetual", "okx_perpetual"])
async def test_a_live_start_without_a_composed_restriction_check_is_refused_for_good(
    connector: str,
) -> None:
    from custos.core.engine_lifecycle import EngineLifecycleRefused

    store = _Store()
    engine = _RealVenueEngine([_ready(_verified(mode="live"))])

    with pytest.raises(EngineLifecycleRefused) as caught:
        await _restriction_supervisor(store, engine).apply(
            delivery_id="live-unchecked",
            verified=_verified(mode="live"),
            runtime_spec=_LIVE_PERPETUAL_SPEC | {"connector": connector},
            credential=_SCOPED_CREDENTIAL,
            artifact=_Artifact(),
        )

    assert caught.value.reason_code == (
        "venue_credential_rejected:venue_credential_check_not_composed"
    )
    assert not isinstance(caught.value, EngineLifecycleBlocked)
    assert engine.events == []
    assert store.events == ["load_state"]


@pytest.mark.asyncio
async def test_a_verified_reading_admits_the_live_start() -> None:
    from structlog.testing import capture_logs

    verified = _verified(mode="live")
    store = _Store()
    engine = _RealVenueEngine([_ready(verified)])
    check = _RestrictionCheck(_restrictions("verified", "binance_key_restrictions_verified"))

    with capture_logs() as events:
        receipt = await _restriction_supervisor(store, engine, check).apply(
            delivery_id="live-verified",
            verified=verified,
            runtime_spec=_LIVE_PERPETUAL_SPEC,
            credential=_SCOPED_CREDENTIAL,
            artifact=_Artifact(),
        )

    assert receipt.deployment_instance_id == INSTANCE
    assert [(c, m) for c, m, _ in check.calls] == [("binance_perpetual", "live")]
    assert check.calls[0][2] == _SCOPED_CREDENTIAL
    assert engine.events == ["deploy", "wait_ready"]
    (logged,) = [e for e in events if e["event"] == "venue_credential_restrictions_verified"]
    assert logged["connector"] == "binance_perpetual"
    assert logged["reason_code"] == "binance_key_restrictions_verified"


@pytest.mark.asyncio
async def test_a_confirmed_violation_refuses_the_live_start_for_good() -> None:
    from structlog.testing import capture_logs

    from custos.core.engine_lifecycle import (
        EngineLifecycleCredentialRejected,
        EngineLifecycleRefused,
        VenueCredentialRestrictionsError,
    )

    store = _Store()
    engine = _RealVenueEngine([_ready(_verified(mode="live"))])
    check = _RestrictionCheck(
        error=VenueCredentialRestrictionsError("binance_key_withdrawals_enabled", violation=True)
    )

    with capture_logs() as events, pytest.raises(EngineLifecycleCredentialRejected) as caught:
        await _restriction_supervisor(store, engine, check).apply(
            delivery_id="live-refused",
            verified=_verified(mode="live"),
            runtime_spec=_LIVE_PERPETUAL_SPEC,
            credential=_SCOPED_CREDENTIAL,
            artifact=_Artifact(),
        )

    assert isinstance(caught.value, EngineLifecycleRefused)
    assert not isinstance(caught.value, EngineLifecycleBlocked)
    assert caught.value.reason_code == "venue_credential_rejected:binance_key_withdrawals_enabled"
    assert engine.events == []
    assert store.events == ["load_state"]
    (logged,) = [e for e in events if e["event"] == "venue_credential_restrictions_refused"]
    assert logged["reason_code"] == "binance_key_withdrawals_enabled"
    assert logged["final"] is True
    assert "violation" not in logged
    rendered = repr(events) + str(caught.value) + repr(caught.value)
    assert _FAKE_KEY not in rendered and _FAKE_SECRET not in rendered


@pytest.mark.asyncio
async def test_a_failed_reading_keeps_the_live_start_retryable() -> None:
    from structlog.testing import capture_logs

    from custos.core.engine_lifecycle import VenueCredentialRestrictionsError

    store = _Store()
    engine = _RealVenueEngine([_ready(_verified(mode="live"))])
    check = _RestrictionCheck(
        error=VenueCredentialRestrictionsError("binance_rate_limited", violation=False)
    )

    with capture_logs() as events, pytest.raises(EngineLifecycleBlocked) as caught:
        await _restriction_supervisor(store, engine, check).apply(
            delivery_id="live-unavailable",
            verified=_verified(mode="live"),
            runtime_spec=_LIVE_PERPETUAL_SPEC,
            credential=_SCOPED_CREDENTIAL,
            artifact=_Artifact(),
        )

    assert caught.value.code.value == "binance_rate_limited"
    assert engine.events == []
    assert store.events == ["load_state"]
    (logged,) = [e for e in events if e["event"] == "venue_credential_restrictions_refused"]
    assert logged["final"] is False


@pytest.mark.asyncio
async def test_a_check_that_answers_an_invalid_status_is_a_failed_reading() -> None:
    engine = _RealVenueEngine([_ready(_verified(mode="live"))])
    check = _RestrictionCheck(_restrictions("something_else"))

    with pytest.raises(EngineLifecycleBlocked) as caught:
        await _restriction_supervisor(_Store(), engine, check).apply(
            delivery_id="live-invalid-status",
            verified=_verified(mode="live"),
            runtime_spec=_LIVE_PERPETUAL_SPEC,
            credential=_SCOPED_CREDENTIAL,
            artifact=_Artifact(),
        )

    assert caught.value.code.value == "venue_credential_restrictions_status_invalid"
    assert engine.events == []


@pytest.mark.asyncio
async def test_a_check_that_fails_unexpectedly_is_a_failed_reading() -> None:
    from structlog.testing import capture_logs

    store = _Store()
    engine = _RealVenueEngine([_ready(_verified(mode="live"))])
    check = _RestrictionCheck(error=KeyError(_FAKE_KEY))

    with capture_logs() as events, pytest.raises(EngineLifecycleBlocked) as caught:
        await _restriction_supervisor(store, engine, check).apply(
            delivery_id="live-check-bug",
            verified=_verified(mode="live"),
            runtime_spec=_LIVE_PERPETUAL_SPEC,
            credential=_SCOPED_CREDENTIAL,
            artifact=_Artifact(),
        )

    assert caught.value.code.value == "venue_credential_check_failed"
    (logged,) = [e for e in events if e["event"] == "venue_credential_check_failed"]
    assert logged["error_type"] == "KeyError"
    assert _FAKE_KEY not in repr(events) + str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "reason", "expected"),
    [
        (
            "not_read",
            "binance_spot_key_restrictions_unjudged",
            "venue_credential_rejected:binance_spot_key_restrictions_unjudged",
        ),
        (
            "not_read",
            "Not A Code",
            "venue_credential_rejected:venue_credential_reason_invalid",
        ),
    ],
)
async def test_a_live_start_without_an_actual_reading_is_refused_for_good(
    status: str, reason: str, expected: str
) -> None:
    from custos.core.engine_lifecycle import EngineLifecycleRefused

    engine = _RealVenueEngine([_ready(_verified(mode="live"))])
    check = _RestrictionCheck(_restrictions(status, reason))

    with pytest.raises(EngineLifecycleRefused) as caught:
        await _restriction_supervisor(_Store(), engine, check).apply(
            delivery_id="live-unread",
            verified=_verified(mode="live"),
            runtime_spec=_LIVE_PERPETUAL_SPEC | {"connector": "binance"},
            credential=_SCOPED_CREDENTIAL,
            artifact=_Artifact(),
        )

    assert caught.value.reason_code == expected
    assert engine.events == []


@pytest.mark.asyncio
async def test_a_live_venue_with_no_implemented_reading_keeps_the_declared_scope_only() -> None:
    verified = _verified(mode="live")
    engine = _RealVenueEngine([_ready(verified)])
    check = _RestrictionCheck(
        _restrictions("not_applicable", "venue_restrictions_reading_not_implemented")
    )

    await _restriction_supervisor(_Store(), engine, check).apply(
        delivery_id="live-okx",
        verified=verified,
        runtime_spec=_LIVE_PERPETUAL_SPEC | {"connector": "okx_perpetual"},
        credential=_SCOPED_CREDENTIAL,
        artifact=_Artifact(),
    )

    assert engine.events == ["deploy", "wait_ready"]


@pytest.mark.asyncio
@pytest.mark.parametrize("composed", [True, False])
async def test_a_testnet_start_is_marked_not_read_and_proceeds(composed: bool) -> None:
    from structlog.testing import capture_logs

    verified = _verified(mode="testnet")
    engine = _RealVenueEngine([_ready(verified)])
    check = _RestrictionCheck(_restrictions("not_read", "binance_demo_has_no_sapi"))

    with capture_logs() as events:
        await _restriction_supervisor(_Store(), engine, check if composed else _NOT_COMPOSED).apply(
            delivery_id="testnet",
            verified=verified,
            runtime_spec={"trading_mode": "testnet", "connector": "binance_perpetual"},
            credential=_SCOPED_CREDENTIAL,
            artifact=_Artifact(),
        )

    assert engine.events == ["deploy", "wait_ready"]
    (logged,) = [e for e in events if e["event"] == "venue_credential_restrictions_not_read"]
    assert logged["trading_mode"] == "testnet"
    assert logged["reason_code"] == (
        "binance_demo_has_no_sapi" if composed else "venue_credential_check_not_composed"
    )
    assert not [e for e in events if e["event"] == "venue_credential_restrictions_verified"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["testnet", "live"])
@pytest.mark.parametrize("final", [True, False])
async def test_an_account_that_differs_or_cannot_be_read_starts_no_engine(
    mode: str, final: bool
) -> None:
    from structlog.testing import capture_logs

    from custos.core.engine_lifecycle import (
        EngineLifecycleCredentialRejected,
        EngineLifecycleCredentialUnavailable,
        VenueCredentialRestrictionsError,
    )

    async def refused(_spec, _credential) -> None:
        raise VenueCredentialRestrictionsError("binance_account_uid_unread", violation=final)

    verified = _verified(mode=mode)
    engine = _RealVenueEngine([_ready(verified)])
    supervisor = _restriction_supervisor(
        _Store(), engine, _RestrictionCheck(_restrictions("verified")), identity=refused
    )
    with (
        capture_logs() as events,
        pytest.raises(
            EngineLifecycleCredentialRejected if final else EngineLifecycleCredentialUnavailable
        ),
    ):
        await supervisor.apply(
            delivery_id="start",
            verified=verified,
            runtime_spec={**_LIVE_PERPETUAL_SPEC, "trading_mode": mode},
            credential=_SCOPED_CREDENTIAL,
            artifact=_Artifact(),
        )
    assert engine.events == []
    # The first unread account is already an alert, not only the last attempt.
    (logged,) = [e for e in events if e["event"].startswith("venue_account_identity_")]
    assert (logged["log_level"], logged["final"]) == ("error", final)


@pytest.mark.asyncio
async def test_a_binance_start_without_an_account_check_is_refused_and_another_venue_is_not() -> (
    None
):
    from custos.core.engine_lifecycle import EngineLifecycleCredentialRejected

    verified = _verified(mode="testnet")
    check = _RestrictionCheck(_restrictions("not_applicable"))
    for connector, starts in (("binance", False), ("sodex_perpetual", True)):
        engine = _RealVenueEngine([_ready(verified)])
        supervisor = _restriction_supervisor(_Store(), engine, check, identity=_NOT_COMPOSED)
        application = supervisor.apply(
            delivery_id="start",
            verified=verified,
            runtime_spec={"trading_mode": "testnet", "connector": connector},
            credential=_SCOPED_CREDENTIAL,
            artifact=_Artifact(),
        )
        if starts:
            await application
        else:
            with pytest.raises(EngineLifecycleCredentialRejected):
                await application
        assert bool(engine.events) is starts


@pytest.mark.asyncio
async def test_a_sandbox_start_never_asks_for_a_reading() -> None:
    verified = _verified()
    check = _RestrictionCheck(error=AssertionError("sandbox must not read"))

    await _restriction_supervisor(_Store(), _RealVenueEngine([_ready(verified)]), check).apply(
        delivery_id="sandbox",
        verified=verified,
        runtime_spec={"trading_mode": "sandbox", "connector": "binance_perpetual"},
        credential={},
        artifact=_Artifact(),
    )

    assert check.calls == []


@pytest.mark.asyncio
async def test_the_declared_scope_stays_a_second_layer_ahead_of_the_reading() -> None:
    engine = _RealVenueEngine([_ready(_verified(mode="live"))])
    check = _RestrictionCheck(_restrictions("verified"))

    with pytest.raises(EngineLifecycleBlocked, match="trade_no_withdraw"):
        await _restriction_supervisor(_Store(), engine, check).apply(
            delivery_id="live-declared-read-only",
            verified=_verified(mode="live"),
            runtime_spec=_LIVE_PERPETUAL_SPEC,
            credential=_SCOPED_CREDENTIAL | {"permission_scope": "read_only"},
            artifact=_Artifact(),
        )

    assert check.calls == []
    assert engine.events == []


def _ready_state(verified, *, observed_status: str = "ready") -> EngineLifecycleDurableState:
    return EngineLifecycleDurableState(
        desired_status="applied",
        applied_generation=verified.command.generation,
        applied_command_fingerprint=verified.command_fingerprint,
        engine_handle="handle-1",
        observed_status=observed_status,
        restart_count=0,
        quarantine_reason=None,
    )


@pytest.mark.asyncio
async def test_a_ready_instance_is_not_read_again_on_redelivery() -> None:
    verified = _verified(mode="live")
    store = _Store(state=_ready_state(verified))
    check = _RestrictionCheck(error=AssertionError("a running instance must not be re-read"))

    receipt = await _restriction_supervisor(
        store, _RealVenueEngine([_ready(verified)]), check
    ).apply(
        delivery_id="live-redelivery",
        verified=verified,
        runtime_spec=_LIVE_PERPETUAL_SPEC,
        credential=_SCOPED_CREDENTIAL,
        artifact=_Artifact(),
    )

    assert receipt.deployment_instance_id == INSTANCE
    assert check.calls == []


@pytest.mark.asyncio
async def test_an_instance_lost_across_a_restart_is_read_before_it_starts_again() -> None:
    from custos.core.engine_lifecycle import (
        EngineLifecycleRefused,
        VenueCredentialRestrictionsError,
    )

    verified = _verified(mode="live")
    store = _Store(state=_ready_state(verified))
    engine = _RealVenueEngine([TimeoutError()])
    check = _RestrictionCheck(
        error=VenueCredentialRestrictionsError("binance_key_rejected", violation=True)
    )

    with pytest.raises(EngineLifecycleRefused) as caught:
        await _restriction_supervisor(store, engine, check).apply(
            delivery_id="live-recovery",
            verified=verified,
            runtime_spec=_LIVE_PERPETUAL_SPEC,
            credential=_SCOPED_CREDENTIAL,
            artifact=_Artifact(),
        )

    assert caught.value.reason_code == "venue_credential_rejected:binance_key_rejected"
    assert len(check.calls) == 1
    assert "deploy" not in engine.events


class _DegradingStore(_Store):
    """Marks the applied row degraded on a restart, as the durable store does."""

    async def record_engine_restart(self, **kwargs):
        count = await super().record_engine_restart(**kwargs)
        self.state = replace(self.state, observed_status="degraded")
        return count


@pytest.mark.asyncio
async def test_a_lost_instance_whose_first_reading_failed_recovers_without_a_second_applied() -> (
    None
):
    from custos.core.engine_lifecycle import VenueCredentialRestrictionsError

    verified = _verified(mode="live")
    store = _DegradingStore(state=_ready_state(verified))
    engine = _RealVenueEngine([TimeoutError(), _ready(verified)])
    check = _RestrictionCheck(
        error=VenueCredentialRestrictionsError("binance_unreachable", violation=False)
    )
    supervisor = _restriction_supervisor(store, engine, check)

    with pytest.raises(EngineLifecycleBlocked):
        await supervisor.apply(
            delivery_id="live-recovery",
            verified=verified,
            runtime_spec=_LIVE_PERPETUAL_SPEC,
            credential=_SCOPED_CREDENTIAL,
            artifact=_Artifact(),
        )
    assert store.state.observed_status == "degraded"
    check.error = None
    check.outcome = _restrictions("verified")

    await supervisor.apply(
        delivery_id="live-recovery",
        verified=verified,
        runtime_spec=_LIVE_PERPETUAL_SPEC,
        credential=_SCOPED_CREDENTIAL,
        artifact=_Artifact(),
    )

    assert "commit_recovered_ready" in store.events
    assert "commit_ready" not in store.events
    assert store.events.count("restart") == 1


def _replacing(verified_prior, store_cls=_Store):
    return store_cls(
        state=EngineLifecycleDurableState(
            desired_status="pending",
            applied_generation=1,
            applied_command_fingerprint=verified_prior.command_fingerprint,
            engine_handle="old-handle",
            observed_status="ready",
            restart_count=0,
            quarantine_reason=None,
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("violation", [False, True])
async def test_a_replacement_reads_before_it_stops_the_running_generation(
    violation: bool,
) -> None:
    from custos.core.engine_lifecycle import (
        EngineLifecycleError,
        VenueCredentialRestrictionsError,
    )

    verified = _verified(mode="live", generation=2)
    store = _replacing(_verified(mode="live"))
    engine = _RealVenueEngine([_ready(verified)])
    reason = "binance_key_withdrawals_enabled" if violation else "binance_rate_limited"
    check = _RestrictionCheck(error=VenueCredentialRestrictionsError(reason, violation=violation))

    with pytest.raises(EngineLifecycleError):
        await _restriction_supervisor(store, engine, check).apply(
            delivery_id="live-replacement",
            verified=verified,
            runtime_spec=_LIVE_PERPETUAL_SPEC,
            credential=_SCOPED_CREDENTIAL,
            artifact=_Artifact(),
        )

    assert engine.events == []
    assert engine.stop_calls == 0
    assert store.events == ["load_state"]


@pytest.mark.asyncio
async def test_a_replacement_with_a_verified_reading_stops_then_starts() -> None:
    verified = _verified(mode="live", generation=2)
    store = _replacing(_verified(mode="live"))
    engine = _RealVenueEngine([_ready(verified)])
    check = _RestrictionCheck(_restrictions("verified"))

    await _restriction_supervisor(store, engine, check).apply(
        delivery_id="live-replacement",
        verified=verified,
        runtime_spec=_LIVE_PERPETUAL_SPEC,
        credential=_SCOPED_CREDENTIAL,
        artifact=_Artifact(),
    )

    assert len(check.calls) == 1
    assert engine.events == ["stop", "deploy", "wait_ready"]


def _crashed_engine(verified, ready_results: list[object]) -> _RealVenueEngine:
    from custos.core.engine_protocol import EngineTerminalEvent

    return _RealVenueEngine(
        ready_results,
        terminal_events=[
            EngineTerminalEvent.from_authority(
                _authority(verified), reason_code="zombie_disconnect", retryable=True
            )
        ],
    )


@pytest.mark.asyncio
async def test_a_crash_restart_with_a_confirmed_violation_is_quarantined() -> None:
    from custos.core.engine_lifecycle import VenueCredentialRestrictionsError

    verified = _verified(mode="live")
    store = _Store(state=_ready_state(verified))
    engine = _crashed_engine(verified, [_ready(verified)])
    check = _RestrictionCheck(
        error=VenueCredentialRestrictionsError("binance_key_withdrawals_enabled", violation=True)
    )

    with pytest.raises(EngineLifecycleQuarantined):
        await _restriction_supervisor(store, engine, check).supervise_once(
            delivery_id="live-crash",
            verified=verified,
            runtime_spec=_LIVE_PERPETUAL_SPEC,
            credential=_SCOPED_CREDENTIAL,
            artifact=_Artifact(),
        )

    assert len(check.calls) == 1
    assert "deploy" not in engine.events
    assert store.terminal == [
        ("retry_exhausted", "venue_credential_rejected:binance_key_withdrawals_enabled")
    ]


_ENGINE_RESTART_BACKOFF = 0.001  # restart_backoff_initial_secs of the restriction supervisor
_DELIVERY_BACKOFF = [10.0, 30.0, 60.0, 120.0]  # CommandDeliveryPolicy between five attempts


@pytest.mark.asyncio
async def test_a_crash_restart_whose_reading_fails_backs_off_like_a_delivery_and_keeps_its_budget() -> (
    None
):
    from custos.core.engine_lifecycle import VenueCredentialRestrictionsError

    verified = _verified(mode="live")
    store = _Store(state=_ready_state(verified))
    engine = _crashed_engine(verified, [_ready(verified)])
    failures = [
        VenueCredentialRestrictionsError("binance_rate_limited", violation=False) for _ in range(4)
    ]

    class _FailsFourTimes(_RestrictionCheck):
        async def __call__(self, connector, trading_mode, credential):
            self.calls.append((connector, trading_mode, dict(credential)))
            if failures:
                raise failures.pop()
            return _restrictions("verified")

    check = _FailsFourTimes()
    sleeps: list[float] = []

    receipt = await _restriction_supervisor(store, engine, check, sleeps=sleeps).supervise_once(
        delivery_id="live-crash",
        verified=verified,
        runtime_spec=_LIVE_PERPETUAL_SPEC,
        credential=_SCOPED_CREDENTIAL,
        artifact=_Artifact(),
    )

    assert receipt is not None
    assert len(check.calls) == 5
    assert sleeps == [_ENGINE_RESTART_BACKOFF, *_DELIVERY_BACKOFF]
    # Only the crash itself is an engine restart; the failed readings are not.
    assert store.events.count("restart") == 1
    assert store.state.restart_count == 1
    assert engine.events.count("deploy") == 1
    assert store.terminal == []


@pytest.mark.asyncio
async def test_a_crash_restart_whose_reading_keeps_failing_is_quarantined_after_the_attempts() -> (
    None
):
    from structlog.testing import capture_logs

    from custos.core.engine_lifecycle import VenueCredentialRestrictionsError

    verified = _verified(mode="live")
    store = _Store(state=_ready_state(verified))
    engine = _crashed_engine(verified, [_ready(verified)])
    check = _RestrictionCheck(
        error=VenueCredentialRestrictionsError("binance_unreachable", violation=False)
    )
    sleeps: list[float] = []

    with capture_logs() as logs, pytest.raises(EngineLifecycleQuarantined):
        await _restriction_supervisor(store, engine, check, sleeps=sleeps).supervise_once(
            delivery_id="live-crash",
            verified=verified,
            runtime_spec=_LIVE_PERPETUAL_SPEC,
            credential=_SCOPED_CREDENTIAL,
            artifact=_Artifact(),
        )

    retries = [e for e in logs if e["event"] == "engine_restart_credential_reading_retry_scheduled"]
    assert [e["last_attempt_in_seconds"] for e in retries] == [220.0, 210.0, 180.0, 120.0]
    assert all("nothing on this runner watches" in e["consequence"] for e in retries)
    (given_up,) = [e for e in logs if e["event"] == "deployment_given_up_positions_unwatched"]
    assert (given_up["log_level"], given_up["reason_code"]) == (
        "error",
        "venue_credential_unavailable:binance_unreachable",
    )
    assert len(check.calls) == 5
    assert sleeps == [_ENGINE_RESTART_BACKOFF, *_DELIVERY_BACKOFF]
    assert store.events.count("restart") == 1
    assert "deploy" not in engine.events
    assert store.terminal == [
        ("retry_exhausted", "venue_credential_unavailable:binance_unreachable")
    ]


@pytest.mark.asyncio
async def test_a_failed_reading_after_earlier_crashes_does_not_spend_the_restart_budget() -> None:
    from custos.core.engine_lifecycle import VenueCredentialRestrictionsError

    verified = _verified(mode="live")
    # One restart already spent; the crash below spends the second of two.
    store = _Store(state=replace(_ready_state(verified), restart_count=1))
    engine = _crashed_engine(verified, [_ready(verified)])
    failures = [VenueCredentialRestrictionsError("binance_rate_limited", violation=False)]

    class _FailsOnce(_RestrictionCheck):
        async def __call__(self, connector, trading_mode, credential):
            self.calls.append((connector, trading_mode, dict(credential)))
            if failures:
                raise failures.pop()
            return _restrictions("verified")

    receipt = await _restriction_supervisor(store, engine, _FailsOnce()).supervise_once(
        delivery_id="live-crash",
        verified=verified,
        runtime_spec=_LIVE_PERPETUAL_SPEC,
        credential=_SCOPED_CREDENTIAL,
        artifact=_Artifact(),
    )

    assert receipt is not None
    assert store.state.restart_count == 2
    assert store.terminal == []


def test_the_classifier_signs_a_refusal_as_final_and_a_failed_reading_as_retryable() -> None:
    from custos.core.engine_lifecycle import (
        EngineLifecycleCredentialRejected,
        EngineLifecycleCredentialUnavailable,
    )
    from custos.core.runner_command_runtime import _classify_failure, _FailureKind

    refused = _classify_failure(
        EngineLifecycleCredentialRejected("binance_key_withdrawals_enabled")
    )
    unavailable = _classify_failure(EngineLifecycleCredentialUnavailable("binance_rate_limited"))

    assert refused.kind is _FailureKind.REFUSED
    assert refused.reason_code == "venue_credential_rejected:binance_key_withdrawals_enabled"
    assert unavailable.kind is _FailureKind.RETRYABLE
    assert unavailable.reason_code == "runtime_dependency_unavailable:binance_rate_limited"


@pytest.mark.parametrize(
    ("kind", "code"),
    [("", "x"), ("Live", "x"), ("live_admission_refused", "has space"), ("a", "b:c")],
)
def test_a_final_refusal_takes_only_closed_codes(kind: str, code: str) -> None:
    from custos.core.engine_lifecycle import EngineLifecycleRefused

    with pytest.raises(ValueError):
        EngineLifecycleRefused(kind, code)


def test_a_final_refusal_is_generic_over_its_kind() -> None:
    from custos.core.engine_lifecycle import EngineLifecycleRefused
    from custos.core.runner_command_runtime import _classify_failure, _FailureKind

    failure = _classify_failure(EngineLifecycleRefused("live_admission_refused", "receipt_stale"))

    assert failure.kind is _FailureKind.REFUSED
    assert failure.reason_code == "live_admission_refused:receipt_stale"


class _LeaseRecordingStore(_Store):
    """Records each lease deadline into a timeline shared with the supervisor's sleeps."""

    def __init__(self, *, timeline: list, superseded_after: int | None = None, **kwargs):
        super().__init__(**kwargs)
        self.timeline = timeline
        self.leases = 0
        self.superseded_after = superseded_after

    async def record_in_progress_lease(self, **kwargs):
        from custos.core.runner_fact import RunnerStateSupersededError

        self.leases += 1
        if self.superseded_after is not None and self.leases > self.superseded_after:
            raise RunnerStateSupersededError("a newer command replaced this one")
        self.timeline.append(("lease", kwargs["lease_until_ns"]))
        await super().record_in_progress_lease(**kwargs)


@pytest.mark.asyncio
async def test_a_crash_restart_reading_renews_its_lease_for_the_back_off_before_sleeping() -> None:
    from custos.core.engine_lifecycle import VenueCredentialRestrictionsError

    verified = _verified(mode="live")
    timeline: list = []
    store = _LeaseRecordingStore(timeline=timeline, state=_ready_state(verified))
    engine = _crashed_engine(verified, [_ready(verified)])
    failures = [
        VenueCredentialRestrictionsError("binance_rate_limited", violation=False) for _ in range(4)
    ]

    class _FailsFourTimes(_RestrictionCheck):
        async def __call__(self, connector, trading_mode, credential):
            if failures:
                raise failures.pop()
            return _restrictions("verified")

    receipt = await _restriction_supervisor(
        store, engine, _FailsFourTimes(), sleeps=timeline
    ).supervise_once(
        delivery_id="live-crash",
        verified=verified,
        runtime_spec=_LIVE_PERPETUAL_SPEC,
        credential=_SCOPED_CREDENTIAL,
        artifact=_Artifact(),
    )

    assert receipt is not None
    now_ns = 10  # the restriction supervisor's clock
    for delay in _DELIVERY_BACKOFF:
        index = timeline.index(delay)
        kind, lease_until_ns = timeline[index - 1]
        assert kind == "lease", f"no lease renewed before the {delay}s back-off"
        assert lease_until_ns >= now_ns + int(delay * 1_000_000_000)


@pytest.mark.asyncio
async def test_a_crash_restart_superseded_while_its_reading_is_retried_ends_quietly() -> None:
    from structlog.testing import capture_logs

    from custos.core.engine_lifecycle import VenueCredentialRestrictionsError

    verified = _verified(mode="live")
    # The first lease is the crash restart's own; the second is the renewal
    # after the first failed reading, by which time a newer command has arrived.
    store = _LeaseRecordingStore(timeline=[], superseded_after=1, state=_ready_state(verified))
    engine = _crashed_engine(verified, [_ready(verified)])
    check = _RestrictionCheck(
        error=VenueCredentialRestrictionsError("binance_rate_limited", violation=False)
    )

    with capture_logs() as logs:
        receipt = await _restriction_supervisor(store, engine, check).supervise_once(
            delivery_id="live-crash",
            verified=verified,
            runtime_spec=_LIVE_PERPETUAL_SPEC,
            credential=_SCOPED_CREDENTIAL,
            artifact=_Artifact(),
        )

    assert receipt is None
    assert store.terminal == []
    assert "deploy" not in engine.events
    assert [e for e in logs if e["event"] == "engine_supervision_superseded"]


class _SupersedingStore(_Store):
    """A newer command replaces this one at the named store write; every write from
    there on finds the desired command changed, as the real store does."""

    def __init__(self, *, at: str, after: int = 0, **kwargs):
        super().__init__(**kwargs)
        self.at = at
        self.after = after
        self.calls: dict[str, int] = {}
        self.superseded = False

    def _write(self, name: str) -> None:
        from custos.core.runner_fact import RunnerStateSupersededError

        self.calls[name] = self.calls.get(name, 0) + 1
        if name == self.at and self.calls[name] > self.after:
            self.superseded = True
        if self.superseded:
            raise RunnerStateSupersededError("a newer command replaced this one")

    async def record_in_progress_lease(self, **kwargs):
        self._write("lease")
        await super().record_in_progress_lease(**kwargs)

    async def record_engine_restart(self, **kwargs):
        self._write("restart")
        return await super().record_engine_restart(**kwargs)

    async def commit_recovered_engine_ready(self, **kwargs):
        self._write("ready")
        await super().commit_recovered_engine_ready(**kwargs)

    async def commit_verified_command_outcome_and_enqueue_fact(self, **kwargs):
        self._write("terminal")
        await super().commit_verified_command_outcome_and_enqueue_fact(**kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("at", "after"),
    [
        # The crash restart's own lease, before anything else is written.
        ("lease", 0),
        # Recording the restart.
        ("restart", 0),
        # The lease the start takes once the reading has passed.
        ("lease", 1),
        # Recording the restarted engine as ready, after it was deployed.
        ("ready", 0),
    ],
)
async def test_a_crash_restart_superseded_at_any_store_write_ends_quietly(at, after) -> None:
    from structlog.testing import capture_logs

    verified = _verified(mode="live")
    store = _SupersedingStore(at=at, after=after, state=_ready_state(verified))
    engine = _crashed_engine(verified, [_ready(verified)])
    check = _RestrictionCheck(outcome=_restrictions("verified"))

    with capture_logs() as logs:
        receipt = await _restriction_supervisor(store, engine, check).supervise_once(
            delivery_id="live-crash",
            verified=verified,
            runtime_spec=_LIVE_PERPETUAL_SPEC,
            credential=_SCOPED_CREDENTIAL,
            artifact=_Artifact(),
        )

    assert receipt is None
    assert store.terminal == []
    assert [e for e in logs if e["event"] == "engine_supervision_superseded"]
    # Whatever the restart deployed before it learnt it was replaced was stopped again.
    if "deploy" in engine.events:
        assert engine.events[-1] == "stop"


@pytest.mark.asyncio
async def test_a_crash_restart_superseded_when_a_violation_quarantines_it_ends_quietly() -> None:
    from structlog.testing import capture_logs

    from custos.core.engine_lifecycle import VenueCredentialRestrictionsError

    verified = _verified(mode="live")
    # The reading confirms a violation; recording the quarantine finds a newer command.
    store = _SupersedingStore(at="terminal", state=_ready_state(verified))
    engine = _crashed_engine(verified, [_ready(verified)])
    check = _RestrictionCheck(
        error=VenueCredentialRestrictionsError("binance_key_withdrawals_enabled", violation=True)
    )

    with capture_logs() as logs:
        receipt = await _restriction_supervisor(store, engine, check).supervise_once(
            delivery_id="live-crash",
            verified=verified,
            runtime_spec=_LIVE_PERPETUAL_SPEC,
            credential=_SCOPED_CREDENTIAL,
            artifact=_Artifact(),
        )

    assert receipt is None
    assert store.calls.get("terminal") == 1
    assert store.terminal == []
    assert "deploy" not in engine.events
    assert [e for e in logs if e["event"] == "engine_supervision_superseded"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["node_still_reaping", "cleanup_stop_failed"])
async def test_a_crash_restart_whose_cleanup_cannot_stop_the_node_ends_supervision_quietly(
    reason,
) -> None:
    """The cleanup stop of a restart is bounded now: one that does not finish ends the
    supervision with an error, instead of quarantining with the node still there or
    ending the runner."""
    from datetime import UTC, datetime

    from structlog.testing import capture_logs

    from custos.core.engine_protocol import EngineStopBoundary

    verified = _verified(mode="live")
    store = _Store(state=_ready_state(verified))

    class _UnreapedEngine(_RealVenueEngine):
        async def stop_at_boundary(self, deployment_instance_id: str):
            self.events.append("stop_at_boundary")
            if reason == "cleanup_stop_failed":
                raise RuntimeError("host cleanup detail")
            return EngineStopBoundary(
                stop_requested_at=datetime.now(UTC),
                node_was_running=True,
                stopped_gracefully=False,
                run_task_failed=False,
                reaped=False,
                stop_effective_at=None,
                reap=asyncio.get_running_loop().create_future(),
            )

    engine = _UnreapedEngine(
        [RuntimeError("engine did not become ready") for _ in range(5)],
        terminal_events=_crashed_engine(verified, []).terminal_events,
    )
    check = _RestrictionCheck(outcome=_restrictions("verified"))

    with capture_logs() as logs:
        receipt = await _restriction_supervisor(store, engine, check).supervise_once(
            delivery_id="live-crash",
            verified=verified,
            runtime_spec=_LIVE_PERPETUAL_SPEC,
            credential=_SCOPED_CREDENTIAL,
            artifact=_Artifact(),
        )

    assert receipt is None
    assert store.terminal == []
    assert engine.events.count("deploy") == 1
    assert engine.events[-1] == "stop_at_boundary"
    (ended,) = [e for e in logs if e["event"] == "engine_supervision_ended_with_node_running"]
    assert ended["log_level"] == "error"
    assert ended["reason_code"] == reason
    assert "host cleanup detail" not in str(logs)


class _FirstEquityEngine(_RealVenueEngine):
    """A venue whose start is recorded together with its first equity."""

    def __init__(self, receipts, equities) -> None:
        super().__init__(receipts)
        self.equities = list(equities)

    def requires_start_equity(self, runtime_spec) -> bool:
        return runtime_spec["connector"] == "binance_perpetual"

    async def observe_start_equity(self, authority):
        self.events.append("observe_equity")
        equity = self.equities.pop(0)
        if isinstance(equity, Exception):
            raise equity
        return equity


@dataclass
class _HoldingStore(_Store):
    committed: list[object] = field(default_factory=list)

    def hold_start_facts(self, verified) -> None:
        self.events.append("hold")

    async def commit_applied_and_enqueue_lifecycle(self, **kwargs):
        self.committed.append(kwargs.get("start_equity"))
        await super().commit_applied_and_enqueue_lifecycle(**kwargs)


async def _start_live(store, engine, verified):
    return await _restriction_supervisor(
        store, engine, _RestrictionCheck(_restrictions("verified"))
    ).apply(
        delivery_id="live",
        verified=verified,
        runtime_spec=_LIVE_PERPETUAL_SPEC,
        credential=_SCOPED_CREDENTIAL,
        artifact=_Artifact(),
    )


@pytest.mark.asyncio
async def test_a_first_start_holds_its_facts_and_is_recorded_with_its_equity() -> None:
    verified = _verified(mode="live")
    store = _HoldingStore()
    engine = _FirstEquityEngine(
        [_ready(verified), _ready(verified)], [RuntimeError("no equity yet"), "equity"]
    )
    await _start_live(store, engine, verified)
    # An engine that is ready but has no equity is a failed attempt like any other.
    assert engine.events == [
        "deploy",
        "wait_ready",
        "observe_equity",
        "stop",
        "deploy",
        "wait_ready",
        "observe_equity",
    ]
    assert store.events == ["load_state", "hold", "lease", "restart", "lease", "commit_ready"]
    assert store.committed == ["equity"]


@pytest.mark.asyncio
async def test_a_start_that_never_observes_an_equity_is_refused() -> None:
    verified = _verified(mode="live")
    store = _HoldingStore()
    engine = _FirstEquityEngine([_ready(verified)] * 3, [RuntimeError("no equity")] * 3)
    with pytest.raises(EngineLifecycleQuarantined):
        await _start_live(store, engine, verified)
    assert store.terminal == [("retry_exhausted", "engine_start_failed")]
    assert engine.events[-1] == "stop"


@pytest.mark.asyncio
async def test_a_recorded_start_recovers_without_holding_its_facts() -> None:
    verified = _verified(mode="live")
    store = _HoldingStore(state=_ready_state(verified))
    engine = _FirstEquityEngine([TimeoutError(), _ready(verified)], [])
    await _start_live(store, engine, verified)
    assert "hold" not in store.events
    assert "observe_equity" not in engine.events
    assert store.events[-1] == "commit_recovered_ready"
