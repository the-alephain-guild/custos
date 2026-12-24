from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from types import SimpleNamespace
from uuid import UUID

import pytest

from custos.artifacts.release_resolver import (
    StrategyReleaseResolutionRejected,
    StrategyReleaseResolutionUnavailable,
)
from custos.core.engine_lifecycle import EngineLifecycleQuarantined
from custos.core.runner_command_intake import (
    CommandDeliveryPolicy,
    CommandIntakeResult,
    CommandIntakeStatus,
    InboundCommandDisposition,
)
from custos.core.runner_command_runtime import (
    RunnerCommandRuntimeCoordinator,
    RunnerCommandRuntimeStatus,
)
from custos.core.runtime_authority import RuntimeStopEvidencePending
from tests.fixtures.toolkit_identity import release_bom, running
from tests.live_admission_fixture import Admitting


class _RuntimeSpec:
    trading_mode = "sandbox"
    credential_scope = SimpleNamespace(scope_id=UUID(int=1), scope_digest="a" * 64)

    def model_dump(self, *, mode: str) -> dict:
        assert mode == "python"
        return {
            "deployment_instance_id": UUID(int=2),
            "deployment_spec_id": UUID(int=3),
            "deployment_spec_digest": "d" * 64,
            "generation": 1,
            "trading_mode": self.trading_mode,
            "connector": "binance",
        }


class _Command:
    deployment_instance_id = UUID(int=2)
    generation = 1
    trading_mode = "sandbox"
    lifecycle_state = "running"
    is_development_source = False
    issued_at = "2026-08-13T22:25:21.954939Z"

    def to_runtime_spec(self) -> _RuntimeSpec:
        return _RuntimeSpec()


VERIFIED = SimpleNamespace(command=_Command(), command_fingerprint="f" * 64)


class _DevelopmentCommand(_Command):
    is_development_source = True

    def to_runtime_spec(self) -> _RuntimeSpec:
        runtime = _RuntimeSpec()
        runtime.trading_mode = self.trading_mode
        return runtime


class _PapertradeSpec(_RuntimeSpec):
    def model_dump(self, *, mode: str) -> dict:
        return super().model_dump(mode=mode) | {"connector": "papertrade", "trading_mode": "live"}


class _PapertradeCommand(_Command):
    trading_mode = "live"

    def to_runtime_spec(self) -> _RuntimeSpec:
        return _PapertradeSpec()


VERIFIED_DEVELOPMENT = SimpleNamespace(
    command=_DevelopmentCommand(),
    command_fingerprint="e" * 64,
)


@dataclass
class _Delivery:
    delivered_count: int = 1
    delivery_id: str = "delivery-1"
    subject: str = "subject"
    data: bytes = b"command"

    def __post_init__(self) -> None:
        self.events: list[str] = []

    async def ack(self) -> None:
        self.events.append("ack")

    async def nak(self, delay=None) -> None:
        self.events.append(f"nak:{delay}")

    async def term(self) -> None:
        self.events.append("term")

    async def in_progress(self) -> None:
        self.events.append("in_progress")


class _Intake:
    def __init__(
        self,
        status=CommandIntakeStatus.PREPARED_FOR_APPLY,
        verified=VERIFIED,
    ) -> None:
        self.status = status
        self.verified = verified

    async def process(self, delivery):
        return CommandIntakeResult(
            status=self.status,
            disposition=InboundCommandDisposition.NONE,
            verified=self.verified,
        )


class _Durability:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    async def commit_verified_terminal_outcome(self, **kwargs):
        self.events.append(f"commit:{kwargs['reason_code']}")
        return SimpleNamespace(committed=True)

    async def check_terminal_outcome_committable(self, **kwargs):
        return None

    async def load_refusal_pending_stop(self, deployment_instance_id):
        return None

    async def record_refusal_pending_stop(self, **kwargs):
        self.events.append(f"pending:{kwargs['stage']}")

    async def delete_refusal_pending_stop(self, verified):
        return False


class _Resolver:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def resolve(self, verified):
        if self.error is not None:
            raise self.error
        return SimpleNamespace(
            release_authority=object(),
            release_statement_bytes=b"statement",
            detached_bundle_path=object(),
            member_paths={"wheel": object()},
            verified_at=object(),
        )


class _ArtifactRuntime:
    async def prepare(self, **kwargs):
        # A release built against the toolkit the image runs, so the live
        # toolkit gate admits it and these tests reach what they test.
        return SimpleNamespace(
            receipt=SimpleNamespace(
                runner_local_policy_decision=SimpleNamespace(policy_id="policy-1")
            ),
            release_authority=SimpleNamespace(release_bom=release_bom()),
        )

    async def activate(self, prepared, *, loader):
        return SimpleNamespace(activation_id="activation-1", strategy=object())


class _DevelopmentArtifactRuntime:
    def __init__(self) -> None:
        self.prepared_for: UUID | None = None

    async def prepare(self, *, deployment_instance_id):
        self.prepared_for = deployment_instance_id
        return SimpleNamespace(receipt=SimpleNamespace(artifact_policy_id="dev-policy-1"))

    async def activate(self, prepared, *, loader):
        return SimpleNamespace(activation_id="development-activation-1", strategy=object())


class _CredentialResolver:
    async def resolve(self, verified, credential_scope):
        return {"scope_digest": "a" * 64}


class _Lifecycle:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.runtime_specs: list[dict] = []

    async def apply(self, **kwargs):
        self.events.append("apply")
        self.runtime_specs.append(kwargs["runtime_spec"])
        return SimpleNamespace(deployment_instance_id=UUID(int=2))

    async def apply_non_running(self, **kwargs):
        self.events.append("apply_non_running")

    async def commit_refusal(self, **kwargs):
        self.events.append(f"refusal:{kwargs['reason_code']}")

    async def stop_replaced_generation(self, verified):
        # This engine does not report its node: a stop that returns is the evidence.
        self.events.append("stop_before_refusal")
        return True

    async def supervise_once(self, **kwargs):
        raise EngineLifecycleQuarantined("fixture supervision complete")


def _coordinator(
    events: list[str],
    resolver,
    *,
    intake=None,
    development_artifact_runtime=None,
    lifecycle=None,
    delivery_policy=None,
):
    policy = delivery_policy or CommandDeliveryPolicy(in_progress_interval_seconds=0.01)
    return RunnerCommandRuntimeCoordinator(
        intake=intake or _Intake(),
        durability=_Durability(events),
        release_resolver=resolver,
        artifact_runtime=_ArtifactRuntime(),
        development_artifact_runtime=development_artifact_runtime,
        entry_point_loader=object(),
        credential_resolver=_CredentialResolver(),
        engine_lifecycle=lifecycle or _Lifecycle(events),
        delivery_policy=policy,
        capability_binding=lambda verified: None,
    )


def test_coordinator_refuses_lifecycle_without_terminal_supervision() -> None:
    lifecycle = SimpleNamespace(apply=object(), apply_non_running=object())

    with pytest.raises(TypeError, match="supervise_once"):
        _coordinator([], _Resolver(), lifecycle=lifecycle)


@pytest.mark.asyncio
async def test_papertrade_opening_requires_handoff_before_artifact_resolution() -> None:
    events: list[str] = []
    verified = SimpleNamespace(command=_PapertradeCommand(), command_fingerprint="e" * 64)
    delivery = _Delivery()
    runtime = _coordinator(
        events,
        _Resolver(StrategyReleaseResolutionRejected("artifact resolution ran before handoff")),
        intake=_Intake(verified=verified),
    )
    result = await runtime.process(delivery)
    assert result.reason_code == "runtime_dependency_unavailable:enginelifecycleblocked"
    assert all("resolution ran before handoff" not in event for event in events)
    assert "apply" not in events


@pytest.mark.asyncio
async def test_applied_command_is_acked_only_after_lifecycle_commit() -> None:
    events: list[str] = []
    delivery = _Delivery()

    result = await _coordinator(events, _Resolver()).process(delivery)

    assert result.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
    assert events == ["apply"]
    assert delivery.events == ["ack"]
    assert result.activation_id == "activation-1"


@pytest.mark.asyncio
async def test_failed_ack_heartbeat_cannot_override_a_successful_apply() -> None:
    heartbeat_failed = asyncio.Event()

    class Delivery(_Delivery):
        async def in_progress(self) -> None:
            self.events.append("in_progress_failed")
            heartbeat_failed.set()
            raise ConnectionError("fixture lease transport unavailable")

    class Lifecycle(_Lifecycle):
        async def apply(self, **kwargs):
            await asyncio.wait_for(heartbeat_failed.wait(), timeout=1)
            return await super().apply(**kwargs)

    events: list[str] = []
    delivery = Delivery(delivered_count=5)

    result = await _coordinator(
        events,
        _Resolver(),
        lifecycle=Lifecycle(events),
    ).process(delivery)

    assert result.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
    assert events == ["apply"]
    assert delivery.events == ["in_progress_failed", "ack"]


@pytest.mark.asyncio
async def test_hung_ack_heartbeat_cannot_block_successful_apply_completion() -> None:
    heartbeat_started = asyncio.Event()
    heartbeat_finished = asyncio.Event()

    class Delivery(_Delivery):
        async def in_progress(self) -> None:
            self.events.append("in_progress_started")
            heartbeat_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0.03)
                heartbeat_finished.set()

    class Lifecycle(_Lifecycle):
        async def apply(self, **kwargs):
            await asyncio.wait_for(heartbeat_started.wait(), timeout=1)
            return await super().apply(**kwargs)

    events: list[str] = []
    delivery = Delivery()

    result = await asyncio.wait_for(
        _coordinator(events, _Resolver(), lifecycle=Lifecycle(events)).process(delivery),
        timeout=0.2,
    )
    await asyncio.wait_for(heartbeat_finished.wait(), timeout=0.2)

    assert result.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
    assert delivery.events == ["in_progress_started", "ack"]


@pytest.mark.asyncio
async def test_applied_running_command_enters_terminal_supervision() -> None:
    supervised = asyncio.Event()

    class Lifecycle(_Lifecycle):
        async def supervise_once(self, **kwargs):
            self.events.append(f"supervise:{kwargs['verified'].command.generation}")
            supervised.set()
            raise EngineLifecycleQuarantined("fixture terminal quarantine")

    events: list[str] = []
    coordinator = _coordinator(events, _Resolver(), lifecycle=Lifecycle(events))

    result = await coordinator.process(_Delivery())
    await asyncio.wait_for(supervised.wait(), timeout=1)
    stop = asyncio.Event()
    stop.set()
    await asyncio.wait_for(coordinator.run_engine_supervision(stop), timeout=1)

    assert result.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
    assert events == ["apply", "supervise:1"]


@pytest.mark.asyncio
async def test_fresh_command_passes_signed_time_as_initial_reconciliation_coverage() -> None:
    events: list[str] = []
    lifecycle = _Lifecycle(events)

    await _coordinator(events, _Resolver(), lifecycle=lifecycle).process(_Delivery())

    assert lifecycle.runtime_specs[0]["reconciliation_coverage_started_at"] == (
        "2026-08-13T22:25:21.954939Z"
    )


@pytest.mark.asyncio
async def test_unavailable_release_resolver_naks_without_ack() -> None:
    delivery = _Delivery(delivered_count=2)
    result = await _coordinator(
        [],
        _Resolver(StrategyReleaseResolutionUnavailable("offline")),
    ).process(delivery)

    assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
    assert delivery.events == ["nak:30.0"]


@pytest.mark.asyncio
async def test_rejected_release_is_durable_before_term() -> None:
    events: list[str] = []
    delivery = _Delivery()
    result = await _coordinator(
        events,
        _Resolver(StrategyReleaseResolutionRejected("conflict")),
    ).process(delivery)

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    # The refusal says the instance is stopped. This engine does not report its
    # node, so a stop that returns is what the refusal is signed after.
    assert events == [
        "stop_before_refusal",
        "commit:artifact_authority_rejected:strategyreleaseresolutionrejected",
    ]
    assert delivery.events == ["term"]


@pytest.mark.asyncio
async def test_idempotent_pending_redelivery_resumes_the_same_runtime_path() -> None:
    delivery = _Delivery(delivered_count=2)
    result = await _coordinator(
        [],
        _Resolver(),
        intake=_Intake(CommandIntakeStatus.IDEMPOTENT_PENDING),
    ).process(delivery)

    assert result.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
    assert delivery.events == ["ack"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sandbox", "testnet"])
async def test_development_source_uses_local_runtime_and_shared_apply_path(mode: str) -> None:
    command = _DevelopmentCommand()
    command.trading_mode = mode
    lifecycle = _Lifecycle([])
    events: list[str] = []
    delivery = _Delivery()
    development_runtime = _DevelopmentArtifactRuntime()
    resolver = _Resolver(AssertionError("production resolver must not be called"))

    result = await _coordinator(
        events,
        resolver,
        intake=_Intake(verified=SimpleNamespace(command=command, command_fingerprint="e" * 64)),
        development_artifact_runtime=development_runtime,
        lifecycle=lifecycle,
    ).process(delivery)

    assert result.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
    assert result.activation_id == "development-activation-1"
    assert development_runtime.prepared_for == UUID(int=2)
    assert lifecycle.events == ["apply"]
    assert lifecycle.runtime_specs[0]["trading_mode"] == mode
    assert delivery.events == ["ack"]


@pytest.mark.asyncio
async def test_durable_development_command_recovers_without_inbound_ack() -> None:
    events: list[str] = []
    development_runtime = _DevelopmentArtifactRuntime()
    lifecycle = _Lifecycle(events)
    subject = _coordinator(
        events,
        _Resolver(AssertionError("production resolver must not be called")),
        intake=_Intake(verified=VERIFIED_DEVELOPMENT),
        development_artifact_runtime=development_runtime,
        lifecycle=lifecycle,
    )

    ready = await subject.recover(VERIFIED_DEVELOPMENT)

    assert ready.deployment_instance_id == UUID(int=2)
    assert development_runtime.prepared_for == UUID(int=2)
    assert events == ["apply"]
    assert lifecycle.runtime_specs[0]["reconciliation_coverage_started_at"] is None


@pytest.mark.asyncio
async def test_development_source_without_local_runtime_retries_fail_closed() -> None:
    delivery = _Delivery()

    result = await _coordinator(
        [],
        _Resolver(),
        intake=_Intake(verified=VERIFIED_DEVELOPMENT),
    ).process(delivery)

    assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
    assert result.reason_code == (
        "runtime_dependency_unavailable:developmentartifactruntimeblocked"
    )
    assert delivery.events == ["nak:10.0"]


@pytest.mark.asyncio
async def test_non_running_command_skips_artifact_resolution_and_activation() -> None:
    events: list[str] = []
    delivery = _Delivery()
    command = SimpleNamespace(
        deployment_instance_id=UUID(int=2),
        generation=2,
        trading_mode="sandbox",
        lifecycle_state="paused",
        is_development_source=True,
    )
    verified = SimpleNamespace(command=command, command_fingerprint="c" * 64)

    result = await _coordinator(
        events,
        _Resolver(AssertionError("release resolution must not run")),
        intake=_Intake(verified=verified),
        development_artifact_runtime=None,
    ).process(delivery)

    assert result.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
    assert result.activation_id is None
    assert result.ready_receipt is None
    assert events == ["apply_non_running"]
    assert delivery.events == ["ack"]


@pytest.mark.asyncio
async def test_held_stop_waits_for_evidence_past_the_broker_delivery_budget() -> None:
    events: list[str] = []
    policy = CommandDeliveryPolicy(
        max_deliver=2,
        quarantine_after_deliveries=2,
        in_progress_interval_seconds=0.002,
        backoff_seconds=(0.01,),
    )
    verified = SimpleNamespace(
        command=SimpleNamespace(
            deployment_instance_id=UUID(int=2),
            generation=2,
            trading_mode="live",
            lifecycle_state="stopped",
        ),
        command_fingerprint="c" * 64,
    )

    class Lifecycle(_Lifecycle):
        async def apply_non_running(self, **kwargs):
            assert kwargs["verified"] is verified
            self.events.append("apply_non_running")
            if len(self.events) <= 4:
                raise RuntimeStopEvidencePending(int(time.time()) + 60)

    coordinator = _coordinator(
        events,
        _Resolver(AssertionError("release resolution must not run")),
        intake=_Intake(verified=verified),
        lifecycle=Lifecycle(events),
        delivery_policy=policy,
    )
    delivery = _Delivery()
    result = await coordinator.process(delivery)
    assert result.status is RunnerCommandRuntimeStatus.DEFERRED_AWAITING_STOP_EVIDENCE
    assert delivery.events == ["ack"]
    assert coordinator.recovery_in_progress(verified.command.deployment_instance_id)
    await asyncio.wait_for(coordinator.recoveries_settled(), timeout=2)
    assert events == ["apply_non_running"] * 5
    assert delivery.events == ["ack"]


# --- the venue's reading of a live credential, through the coordinator -------

_LIVE_KEY = "fake-coordinator-api-key-0123456789"


class _LiveRuntimeSpec(_RuntimeSpec):
    def model_dump(self, *, mode: str) -> dict:
        return super().model_dump(mode=mode) | {
            "trading_mode": "live",
            "connector": "binance_perpetual",
            "promotion_id": "promotion-1",
            "promotion_evidence_digest": "c" * 64,
        }


class _LiveCommand(_Command):
    deployment_spec_id = UUID(int=3)
    deployment_spec_digest = "d" * 64
    trading_mode = "live"

    def to_runtime_spec(self) -> _RuntimeSpec:
        return _LiveRuntimeSpec()


LIVE_VERIFIED = SimpleNamespace(command=_LiveCommand(), command_fingerprint="9" * 64)


class _LiveCredentialResolver:
    async def resolve(self, verified, credential_scope):
        return {
            "scope_digest": "a" * 64,
            "permission_scope": "trade_no_withdraw",
            "api_key": _LIVE_KEY,
            "api_secret": "fake-coordinator-api-secret",
        }


class _LifecycleStore:
    def __init__(self, state) -> None:
        self.state = state
        self.events: list[str] = []
        self.terminal: list[str] = []

    async def load_released_generation(self, _instance):
        return None

    async def load_engine_lifecycle_state(self, verified):
        self.events.append("load_state")
        return self.state

    async def record_in_progress_lease(self, **kwargs):
        self.events.append("lease")

    async def record_engine_restart(self, **kwargs):
        from dataclasses import replace

        self.events.append(f"restart:{kwargs['reason_code']}")
        self.state = replace(self.state, restart_count=self.state.restart_count + 1)
        return self.state.restart_count

    async def commit_verified_command_outcome_and_enqueue_fact(self, **kwargs):
        self.terminal.append(kwargs["reason_code"])

    async def commit_recovered_engine_ready(self, **kwargs):
        self.events.append("commit_recovered_ready")

    async def commit_applied_and_enqueue_lifecycle(self, **kwargs):
        self.events.append("commit_ready")


class _LiveEngine:
    def __init__(self, terminal_events=()) -> None:
        self.events: list[str] = []
        self.terminal_events = list(terminal_events)

    def supports_trading_mode(self, mode: str) -> bool:
        return True

    def supports_venue(self, venue: str, mode: str) -> bool:
        return True

    async def deploy(self, spec, credential, artifact) -> str:
        self.events.append("deploy")
        return "handle"

    async def stop(self, deployment_instance_id: str) -> None:
        self.events.append("stop")

    async def wait_ready(self, authority, *, timeout_secs: float):
        raise AssertionError("no engine may start in these tests")

    async def wait_terminal(self, authority):
        return self.terminal_events.pop(0)


def _live_supervisor(store, engine, error: BaseException, live_admission=None):
    from custos.artifacts.runtime import ArtifactRuntimeCapabilityV1
    from custos.core.engine_lifecycle import EngineLifecycleConfig, EngineLifecycleSupervisor

    async def check(connector, trading_mode, credential):
        raise error

    async def no_sleep(_delay: float) -> None:
        return None

    return EngineLifecycleSupervisor(
        engine=engine,
        state_store=store,
        artifact_capability=ArtifactRuntimeCapabilityV1.production_ready(),
        config=EngineLifecycleConfig(
            restart_budget=2,
            restart_backoff_initial_secs=0.001,
            restart_backoff_max_secs=0.01,
        ),
        sleep=no_sleep,
        venue_credential_restrictions=check,
        live_admission=live_admission or Admitting(),
    )


def _pending_state():
    from custos.core.engine_lifecycle import EngineLifecycleDurableState

    return EngineLifecycleDurableState(
        desired_status="pending",
        applied_generation=None,
        applied_command_fingerprint=None,
        engine_handle=None,
        observed_status=None,
        restart_count=0,
        quarantine_reason=None,
    )


def _live_coordinator(events: list[str], lifecycle) -> RunnerCommandRuntimeCoordinator:
    return RunnerCommandRuntimeCoordinator(
        intake=_Intake(verified=LIVE_VERIFIED),
        durability=_Durability(events),
        release_resolver=_Resolver(),
        artifact_runtime=_ArtifactRuntime(),
        development_artifact_runtime=None,
        entry_point_loader=object(),
        credential_resolver=_LiveCredentialResolver(),
        engine_lifecycle=lifecycle,
        delivery_policy=CommandDeliveryPolicy(in_progress_interval_seconds=0.01),
        capability_binding=lambda verified: None,
        runtime_toolkit_identity=running(),
    )


@pytest.mark.asyncio
async def test_a_confirmed_key_violation_is_committed_as_a_final_refusal() -> None:
    # The reason code is the runner's local record of the refusal. The signed
    # lifecycle fact carries only the outcome (retry_exhausted) and the observed
    # lifecycle state: RunnerDeploymentLifecycleFact.v1 has no reason field.
    from custos.core.engine_lifecycle import VenueCredentialRestrictionsError

    events: list[str] = []
    store = _LifecycleStore(_pending_state())
    engine = _LiveEngine()
    delivery = _Delivery()
    lifecycle = _live_supervisor(
        store,
        engine,
        VenueCredentialRestrictionsError("binance_key_withdrawals_enabled", violation=True),
    )

    result = await _live_coordinator(events, lifecycle).process(delivery)

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert result.reason_code == "venue_credential_rejected:binance_key_withdrawals_enabled"
    assert events == ["commit:venue_credential_rejected:binance_key_withdrawals_enabled"]
    assert delivery.events == ["term"]
    # Nothing was started; the one stop is the one a refusal signed as stopped
    # takes on an engine that does not report its node.
    assert engine.events == ["stop"]
    assert store.events == ["load_state"]


@pytest.mark.asyncio
async def test_a_failed_key_reading_is_retried_not_refused() -> None:
    from custos.core.engine_lifecycle import VenueCredentialRestrictionsError

    events: list[str] = []
    engine = _LiveEngine()
    delivery = _Delivery()
    lifecycle = _live_supervisor(
        _LifecycleStore(_pending_state()),
        engine,
        VenueCredentialRestrictionsError("binance_rate_limited", violation=False),
    )

    result = await _live_coordinator(events, lifecycle).process(delivery)

    assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
    assert result.reason_code == "runtime_dependency_unavailable:binance_rate_limited"
    assert events == []
    assert delivery.events == ["nak:10.0"]
    assert engine.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("violation", [True, False])
async def test_a_crash_restart_refused_by_the_key_reading_leaves_the_runner_running(
    violation: bool,
) -> None:
    from custos.core.engine_lifecycle import (
        EngineLifecycleDurableState,
        VenueCredentialRestrictionsError,
    )
    from custos.core.engine_protocol import EngineLifecycleAuthority, EngineTerminalEvent

    authority = EngineLifecycleAuthority.from_verified_command(LIVE_VERIFIED)
    store = _LifecycleStore(
        EngineLifecycleDurableState(
            desired_status="applied",
            applied_generation=1,
            applied_command_fingerprint=LIVE_VERIFIED.command_fingerprint,
            engine_handle="handle",
            observed_status="ready",
            restart_count=0,
            quarantine_reason=None,
        )
    )
    engine = _LiveEngine(
        [
            EngineTerminalEvent.from_authority(
                authority, reason_code="zombie_disconnect", retryable=True
            )
        ]
    )
    reason = "binance_key_withdrawals_enabled" if violation else "binance_unreachable"
    lifecycle = _live_supervisor(
        store, engine, VenueCredentialRestrictionsError(reason, violation=violation)
    )
    coordinator = _live_coordinator([], lifecycle)

    coordinator._start_engine_supervision(
        delivery_id="delivery-1",
        verified=LIVE_VERIFIED,
        runtime_spec=_LiveRuntimeSpec().model_dump(mode="python"),
        credential=await _LiveCredentialResolver().resolve(LIVE_VERIFIED, None),
        artifact=SimpleNamespace(activation_id="activation-1", strategy=object()),
        artifact_policy_id="policy-1",
    )
    task = coordinator._engine_supervisions[LIVE_VERIFIED.command.deployment_instance_id]
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=2)
    stop = asyncio.Event()
    stop.set()
    await asyncio.wait_for(coordinator.run_engine_supervision(stop), timeout=1)

    assert coordinator._engine_supervision_failures.empty()
    assert "deploy" not in engine.events
    assert store.terminal == [
        "venue_credential_rejected:binance_key_withdrawals_enabled"
        if violation
        else "venue_credential_unavailable:binance_unreachable"
    ]
