"""Every refusal signed as ``stopped`` is signed only once no node of the instance runs.

Real RunnerStateStore (sqlite), real EngineLifecycleSupervisor and real
RunnerCommandRuntimeCoordinator, driven through ``process()`` as in
``test_runner_replacement_failure_modes``. These cases cover what happens when
the node cannot be stopped in time: from the local exhaustion boundary on the
delivery is acknowledged, nothing is signed, a pending record is kept durably
and a background task keeps stopping the node; a newer command takes the
instance over; a restart clears the record (a conflict is signed first). They
also cover every other path that signs ``stopped``: a stop, pause or archive
that is exhausted, a conflict and an exhausted intake, and a startup recovery
that is refused.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from structlog.testing import capture_logs

from custos.artifacts.release_resolver import StrategyReleaseResolutionRejected
from custos.core.engine_lifecycle import (
    EngineLifecycleConfig,
    EngineLifecycleCredentialRejected,
)
from custos.core.engine_protocol import (
    EngineDependencyUnavailable,
    EngineFlattenUnfinished,
    EngineNodeHolder,
    EngineStopBoundary,
)
from custos.core.runner_command_intake import (
    CommandIntakeResult,
    CommandIntakeStatus,
    CommandTerminalOutcome,
    InboundCommandDisposition,
)
from custos.core.runner_command_runtime import RunnerCommandRuntimeStatus
from custos.core.runner_fact import RunnerFactContractError, RunnerStateSupersededError
from tests.test_runner_command_runtime import _ArtifactRuntime, _Delivery
from tests.test_runner_fact_store import _verified_command
from tests.test_runner_replacement_failure_modes import (
    POLICY,
    _applied_row,
    _events,
    _lifecycle_facts,
    _next_generation,
    _NodeEngine,
    _Resolver,
    _Scenario,
)

REJECTED = EngineLifecycleCredentialRejected("binance_key_withdrawals_enabled")


class _ThirdArtifactRuntime(_ArtifactRuntime):
    async def activate(self, prepared, *, loader):
        return SimpleNamespace(activation_id="activation-3", strategy=object())


class _ScriptedIntake:
    """Hands the coordinator one prepared result per delivery, as the real intake would."""

    def __init__(self, verified, status=CommandIntakeStatus.PREPARED_FOR_APPLY, **extra):
        self.result = CommandIntakeResult(
            status=status,
            disposition=InboundCommandDisposition.NONE,
            verified=verified,
            **extra,
        )

    async def process(self, delivery):
        return self.result


class _GenerationEngine(_NodeEngine):
    """Knows which generation its node runs, and refuses a terminal wait for another one."""

    def __init__(self) -> None:
        super().__init__()
        self.generation: int | None = None
        self.fail_ready_for: set[int] = set()
        self.fail_stop_of: set[int] = set()
        self.fail_deploy_for: set[int] = set()

    async def deploy(self, spec, credential, artifact):
        generation = int(spec["generation"])
        if generation in self.fail_deploy_for:
            self.events.append("deploy_unavailable")
            raise EngineDependencyUnavailable("venue gateway unavailable")
        handle = await super().deploy(spec, credential, artifact)
        self.generation = generation
        return handle

    async def stop(self, instance):
        if self.running and self.generation in self.fail_stop_of:
            self.events.append("stop")
            raise RuntimeError("shutdown preserve confirmation timed out")
        await super().stop(instance)

    async def wait_ready(self, authority, *, timeout_secs):
        if authority.generation in self.fail_ready_for:
            raise RuntimeError("engine did not become ready")
        return await super().wait_ready(authority, timeout_secs=timeout_secs)

    async def wait_terminal(self, authority):
        if self.running and self.generation != authority.generation:
            raise RuntimeError("engine terminal authority differs from deployed instance")
        return await super().wait_terminal(authority)

    def node_holder(self) -> EngineNodeHolder | None:
        if not self.running or self.instance is None:
            return None
        fields = {"deployment_instance_id": self.instance, "releasing": False}
        if "generation" in EngineNodeHolder.__dataclass_fields__:
            fields["generation"] = self.generation
        return EngineNodeHolder(**fields)


class _BoundaryEngine(_NodeEngine):
    """Stops as NtTradingNodeHost does: a node that outlives its cancellation is reaped
    in the background, and a plain stop waits for that reap."""

    def __init__(self) -> None:
        super().__init__()
        self.reap: asyncio.Future | None = None

    async def stop_at_boundary(self, instance):
        self.events.append("stop_at_boundary")
        if self.reap is None:
            self.reap = asyncio.get_running_loop().create_future()
        return EngineStopBoundary(
            stop_requested_at=datetime.now(UTC),
            node_was_running=True,
            stopped_gracefully=False,
            run_task_failed=False,
            reaped=False,
            stop_effective_at=None,
            reap=self.reap,
        )

    async def stop(self, instance):
        boundary = await self.stop_at_boundary(instance)
        await boundary.reap


class _PendingScenario(_Scenario):
    """The replacement scenario, with the background stop's back-off under the test's control."""

    def __init__(self, tmp_path, *, engine=None, config=None, **kwargs) -> None:
        super().__init__(tmp_path, **kwargs)
        if engine is not None:
            self.engine = engine
            self.supervisor._engine = engine
        if config is not None:
            self.supervisor._config = config
        self.back_offs: list[float] = []
        self.release_back_off = asyncio.Event()
        self.release_back_off.set()
        # None lets every background attempt run once released; a number lets that many.
        self.attempt_permits: int | None = None
        self.backing_off = False

    async def background_sleep(self, delay: float) -> None:
        self.back_offs.append(delay)
        self.backing_off = True
        try:
            await self.release_back_off.wait()
            while self.attempt_permits is not None and self.attempt_permits <= 0:
                await asyncio.sleep(0.001)
        finally:
            self.backing_off = False
        if self.attempt_permits is not None:
            self.attempt_permits -= 1
        await asyncio.sleep(0)

    async def run_background_attempts(self, count: int) -> None:
        """Let exactly ``count`` background attempts run, then wait until the task is
        back in its back-off, or has ended."""

        self.attempt_permits = 0
        self.release_back_off.set()
        await self.until(lambda: self.backing_off)
        start = len(self.back_offs)
        self.attempt_permits = count
        await self.until(
            lambda: len(self.back_offs) >= start + count or self.pending_task() is None
        )

    def _coordinator(self, verified):
        coordinator = super()._coordinator(verified)
        coordinator._sleep = self.background_sleep
        return coordinator

    def hold_background(self) -> None:
        self.release_back_off.clear()

    def use_intake(self, intake) -> None:
        self.coordinator._intake = intake

    @property
    def instance(self):
        return self.first.command.deployment_instance_id

    async def pending(self):
        return await self.store.load_refusal_pending_stop(self.instance)

    def pending_task(self):
        return self.coordinator._pending_stops.get(self.instance)

    async def until(self, predicate, timeout: float = 2.0) -> None:
        async def wait():
            while not predicate():
                await asyncio.sleep(0.001)

        await asyncio.wait_for(wait(), timeout)

    async def start_first_generation_without_successor(self) -> None:
        _, _, self.first = _verified_command()
        await self._record(self.first, "activation-1", "c")
        self.spec = self.first.command.to_runtime_spec().model_dump(mode="python")
        self.artifact = SimpleNamespace(activation_id="activation-1", strategy=object())
        await self.supervisor.apply(
            delivery_id="delivery-gen1",
            verified=self.first,
            runtime_spec=self.spec,
            credential=dict(self.old_credential),
            artifact=self.artifact,
        )
        self.second = self.first
        self.coordinator = self._coordinator(self.first)
        self.coordinator._start_engine_supervision(
            delivery_id="delivery-gen1",
            verified=self.first,
            runtime_spec=self.spec,
            credential=dict(self.old_credential),
            artifact=self.artifact,
            artifact_policy_id=None,
        )
        await asyncio.sleep(0)
        self.engine.events.clear()

    async def reach_boundary_with_a_stuck_stop(self):
        self.read_answers(REJECTED)
        self.engine.failing_stops = 1_000
        for attempt in range(1, POLICY.max_deliver):
            result, _ = await self.deliver_once(attempt)
            assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
        return await self.deliver_once(POLICY.max_deliver)

    async def close(self) -> None:
        await self.coordinator.close_pending_stops()
        await super().close()


def _non_running(lifecycle_state: str):
    def mutate(event):
        _next_generation(event)
        event["payload"]["lifecycle_state"] = lifecycle_state

    return mutate


def _conflicting(event):
    event["occurred_at"] = "2026-07-15T00:00:01.000000000Z"


def _pending_rows(database) -> list[tuple]:
    with sqlite3.connect(database) as connection:
        return connection.execute(
            "SELECT generation, outcome, stage FROM runner_refusal_pending_stop"
        ).fetchall()


# --- a stop that keeps failing: acknowledged, recorded, stopped in the background


@pytest.mark.asyncio
async def test_a_stop_still_failing_at_the_boundary_is_acknowledged_recorded_and_unsigned(
    tmp_path,
) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.hold_background()

    with capture_logs() as logs:
        result, delivery = await scenario.reach_boundary_with_a_stuck_stop()

    assert result.status is RunnerCommandRuntimeStatus.DEFERRED_AWAITING_REFUSAL_STOP
    assert "ack" in delivery.events
    assert not [event for event in delivery.events if event.startswith(("nak", "term"))]
    assert scenario.second_generation_facts() == []
    assert scenario.running_at_signing == []
    assert scenario.engine.running is True
    assert scenario.supervised_generation == 1
    pending = await scenario.pending()
    assert pending.verified.command.generation == 2
    assert pending.outcome == "retry_exhausted"
    assert pending.stage == "stop"
    assert pending.running_generation == 1
    assert pending.reason_code == "venue_credential_rejected:binance_key_withdrawals_enabled"
    (stuck,) = _events(logs, "replaced_generation_stop_stuck")
    assert stuck["log_level"] == "error"
    assert stuck["generation"] == 2
    assert stuck["delivered_count"] == POLICY.max_deliver
    assert len(_events(logs, "replaced_generation_stop_failed")) == POLICY.max_deliver - 1
    assert scenario.pending_task() is not None
    await scenario.close()


@pytest.mark.asyncio
async def test_the_background_task_keeps_stopping_and_signs_once_the_node_is_gone(
    tmp_path,
) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.hold_background()
    await scenario.reach_boundary_with_a_stuck_stop()
    scenario.engine.events.clear()

    with capture_logs() as logs:
        scenario.release_back_off.set()
        await scenario.until(lambda: scenario.engine.events.count("stop") >= 3)
        scenario.engine.failing_stops = 0
        await scenario.until(lambda: scenario.pending_task() is None)

    assert scenario.back_offs[0] == POLICY.backoff_for(POLICY.max_deliver)
    stuck = _events(logs, "replaced_generation_stop_stuck")
    assert len(stuck) >= 3
    assert all(entry["log_level"] == "error" for entry in stuck)
    assert scenario.running_at_signing == [False]
    assert scenario.engine.running is False
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    assert await scenario.pending() is None
    assert _pending_rows(scenario.database) == []
    assert scenario.supervised_generation is None
    await scenario.close()


@pytest.mark.asyncio
async def test_a_redelivery_of_the_recorded_refusal_is_acknowledged_without_stopping_again(
    tmp_path,
) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.hold_background()
    await scenario.reach_boundary_with_a_stuck_stop()
    scenario.engine.events.clear()

    result, delivery = await scenario.deliver_once(POLICY.max_deliver + 1)

    assert result.status is RunnerCommandRuntimeStatus.DEFERRED_AWAITING_REFUSAL_STOP
    assert delivery.events[-1] == "ack"
    assert scenario.engine.events == []
    assert scenario.second_generation_facts() == []
    assert (await scenario.pending()).verified.command.generation == 2
    await scenario.close()


@pytest.mark.asyncio
async def test_a_newer_command_takes_the_instance_over_and_the_refusal_is_left_unsigned(
    tmp_path,
) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.hold_background()
    await scenario.reach_boundary_with_a_stuck_stop()
    background = scenario.pending_task()
    _, _, third = _verified_command(
        mutate_event=lambda event: (_next_generation(event), _next_generation(event))
    )
    await scenario._record(third, "activation-3", "f")
    scenario.use_intake(_ScriptedIntake(third))
    scenario.coordinator._artifact_runtime = _ThirdArtifactRuntime()
    scenario.read_answers(None)
    scenario.engine.failing_stops = 0
    scenario.engine.events.clear()

    with capture_logs() as logs:
        result = await scenario.coordinator.process(
            _Delivery(delivered_count=1, delivery_id="delivery-gen3")
        )

    assert result.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
    assert background.done()
    assert await scenario.pending() is None
    (handed_over,) = _events(logs, "refusal_pending_stop_handed_over")
    assert handed_over["log_level"] == "warning"
    assert handed_over["refused_generation"] == 2
    assert handed_over["refused_command_fingerprint"] == scenario.second.command_fingerprint
    assert handed_over["generation"] == 3
    assert scenario.second_generation_facts() == []
    assert scenario.facts_for(3) == [("applied", "running")]
    assert scenario.engine.events == ["stop", "deploy"]
    await scenario.close()


@pytest.mark.asyncio
async def test_a_new_command_waiting_behind_a_background_stop_keeps_its_delivery_alive(
    tmp_path,
) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.hold_background()
    await scenario.reach_boundary_with_a_stuck_stop()
    stop_started = asyncio.Event()
    finish_stop = asyncio.Event()
    plain_stop = scenario.engine.stop

    async def slow_stop(instance):
        stop_started.set()
        await finish_stop.wait()
        scenario.engine.failing_stops = 0
        await plain_stop(instance)

    scenario.engine.stop = slow_stop
    scenario.release_back_off.set()
    await asyncio.wait_for(stop_started.wait(), 2)
    _, _, third = _verified_command(
        mutate_event=lambda event: (_next_generation(event), _next_generation(event))
    )
    await scenario._record(third, "activation-3", "f")
    scenario.use_intake(_ScriptedIntake(third))
    scenario.coordinator._artifact_runtime = _ThirdArtifactRuntime()
    scenario.read_answers(None)
    delivery = _Delivery(delivered_count=1, delivery_id="delivery-gen3")
    processing = asyncio.create_task(scenario.coordinator.process(delivery))
    await scenario.until(lambda: delivery.events.count("in_progress") >= 3)
    finish_stop.set()
    result = await asyncio.wait_for(processing, 2)

    assert result.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
    assert delivery.events.count("ack") == 1
    assert not [event for event in delivery.events if event.startswith(("nak", "term"))]
    # The newer command was recorded while the background stop ran, so the refusal it
    # replaced is left unsigned, as at a takeover.
    assert scenario.second_generation_facts() == []
    assert await scenario.pending() is None
    assert scenario.facts_for(3) == [("applied", "running")]
    await scenario.close()


# --- a restart: the record is cleared; a conflict is signed before recovery ---------


@pytest.mark.asyncio
async def test_a_restart_clears_an_exhausted_refusal_and_recovers_the_recorded_generation(
    tmp_path,
) -> None:
    from custos.cli._daemon import _settle_refusal_pending_stops

    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.hold_background()
    await scenario.reach_boundary_with_a_stuck_stop()
    await scenario.coordinator.close_pending_stops()

    with capture_logs() as logs:
        held = await _settle_refusal_pending_stops(scenario.store, scenario.coordinator)

    assert held == {}
    assert await scenario.pending() is None
    (cleared,) = _events(logs, "refusal_pending_stop_cleared_on_restart")
    assert cleared["log_level"] == "error"
    assert cleared["generation"] == 2
    identities = await scenario.store.list_recoverable_desired_command_identities()
    assert [identity.generation for identity in identities] == [2]
    assert scenario.second_generation_facts() == []
    await scenario.close()


async def _record_a_stuck_conflict(scenario: _PendingScenario):
    _, _, conflicting = _verified_command(mutate_event=_conflicting)
    assert conflicting.command.generation == scenario.first.command.generation
    scenario.use_intake(
        _ScriptedIntake(
            conflicting,
            status=CommandIntakeStatus.PENDING_STOPPED_OUTCOME,
            reason_code="same_generation_different_exact_bytes",
            pending_outcome=CommandTerminalOutcome.CONFLICT,
        )
    )
    scenario.engine.failing_stops = 1_000
    result, delivery = await scenario.deliver_once(POLICY.max_deliver)
    assert result.status is RunnerCommandRuntimeStatus.DEFERRED_AWAITING_REFUSAL_STOP
    return conflicting


@pytest.mark.asyncio
async def test_a_restart_signs_a_pending_conflict_before_anything_is_recovered(tmp_path) -> None:
    from custos.cli._daemon import _start_command_intake

    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation_without_successor()
    scenario.hold_background()
    conflicting = await _record_a_stuck_conflict(scenario)
    await scenario.coordinator.close_pending_stops()
    scheduled: list = []
    runtime = SimpleNamespace(schedule_recoveries=scheduled.extend)

    await _start_command_intake(
        state_store=scenario.store,
        command_runtime=runtime,
        capability=None,
        control_consumer=None,
        clients={},
        enabled_modes=(),
        stop=asyncio.Event(),
    )

    assert scheduled == []
    assert await scenario.pending() is None
    conflict_facts = [
        (fact["outcome"], fact["lifecycle_state"])
        for fact in _lifecycle_facts(scenario.database)
        if fact["command_fingerprint"] == conflicting.command_fingerprint
    ]
    assert conflict_facts == [("conflict", "stopped")]
    assert _applied_row(scenario.database)["observed_status"] == "quarantined"
    assert await scenario.store.list_recoverable_desired_command_identities() == ()
    await scenario.close()


@pytest.mark.asyncio
async def test_a_conflict_that_cannot_be_signed_after_a_restart_keeps_its_instance_down(
    tmp_path,
) -> None:
    from custos.cli._daemon import _start_command_intake

    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation_without_successor()
    scenario.hold_background()
    await _record_a_stuck_conflict(scenario)
    await scenario.coordinator.close_pending_stops()

    async def refuse(**kwargs):
        raise RunnerFactContractError("instance is not bound by the runner capability")

    scenario.store.commit_verified_terminal_outcome = refuse
    scheduled: list = []
    runtime = scenario.coordinator
    runtime.schedule_recoveries = scheduled.extend

    with capture_logs() as logs:
        await _start_command_intake(
            state_store=scenario.store,
            command_runtime=runtime,
            capability=None,
            control_consumer=None,
            clients={},
            enabled_modes=(),
            stop=asyncio.Event(),
        )

    assert scheduled == []
    (unsigned,) = _events(logs, "refusal_pending_conflict_unsigned_after_restart")
    assert unsigned["log_level"] == "error"
    assert (await scenario.pending()).outcome == "conflict"
    await scenario.close()


@pytest.mark.asyncio
async def test_durable_refusal_keeps_a_worker_if_acknowledgement_fails(tmp_path):
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.hold_background()
    scenario.read_answers(REJECTED)
    scenario.engine.failing_stops = 1
    delivery = _Delivery(delivered_count=POLICY.max_deliver)

    async def lost_ack():
        raise OSError("acknowledgement failed")

    delivery.ack = lost_ack
    try:
        with pytest.raises(OSError, match="acknowledgement failed"):
            await scenario.coordinator.process(delivery)
        assert (await scenario.pending()).delivery_id == delivery.delivery_id
        assert scenario.coordinator.pending_stop_in_progress(scenario.instance)
        assert scenario.running_at_signing == []
        await scenario.run_background_attempts(1)
        assert await scenario.pending() is None
        assert scenario.running_at_signing == [False]
        assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    finally:
        await scenario.close()


async def _restart_with_unsigned_conflict(tmp_path):
    from custos.cli._daemon import _start_command_intake

    previous = _PendingScenario(tmp_path)
    await previous.start_first_generation_without_successor()
    previous.hold_background()
    conflicting = await _record_a_stuck_conflict(previous)
    pending = await previous.pending()
    await previous.close()

    # Only the database survives. The old process has no node or tasks here.
    scenario = _PendingScenario(tmp_path)
    scenario.first = previous.first
    scenario.coordinator = scenario._coordinator(conflicting)
    scenario.use_intake(previous.coordinator._intake)
    scenario.hold_background()
    scheduled = []
    scenario.coordinator.schedule_recoveries = scheduled.extend
    commit = scenario.store.commit_verified_terminal_outcome
    attempts = []

    async def temporarily_unbound(**kwargs):
        attempts.append(kwargs)
        raise RunnerFactContractError("instance is not bound by the runner capability")

    scenario.store.commit_verified_terminal_outcome = temporarily_unbound
    subscriptions = []

    class Client:
        async def subscribe_control(self):
            subscriptions.append(scenario.coordinator.pending_stop_in_progress(scenario.instance))
            return object()

    class Consumer:
        async def run(self, *, client, subscription, stop):
            await stop.wait()

    stop = asyncio.Event()
    tasks = await _start_command_intake(
        state_store=scenario.store,
        command_runtime=scenario.coordinator,
        capability=None,
        control_consumer=Consumer(),
        clients={"sandbox": Client()},
        enabled_modes=("sandbox",),
        stop=stop,
    )
    stop.set()
    await asyncio.gather(*tasks)
    assert subscriptions == [True]
    assert scheduled == []
    assert len(attempts) == 1
    assert (
        await scenario.pending()
    ).verified.command_fingerprint == conflicting.command_fingerprint
    return scenario, pending, attempts, commit


@pytest.mark.asyncio
@pytest.mark.parametrize("redeliver", [False, True])
async def test_restart_retries_the_original_conflict_once_binding_returns(tmp_path, redeliver):
    scenario, pending, attempts, commit = await _restart_with_unsigned_conflict(tmp_path)
    try:
        worker = scenario.pending_task()
        if redeliver:
            result, delivery = await scenario.deliver_once(POLICY.max_deliver + 1)
            assert result.status is RunnerCommandRuntimeStatus.DEFERRED_AWAITING_REFUSAL_STOP
            assert delivery.events[-1] == "ack"
            assert scenario.pending_task() is worker
        assert worker is not None and not worker.done()
        await scenario.run_background_attempts(1)
        assert len(attempts) == 2
        assert attempts[1]["delivery_id"] == pending.delivery_id
        assert attempts[1]["reason_code"] == pending.reason_code
        assert attempts[1]["outcome"] == "conflict"
        assert attempts[1]["verified"].command_fingerprint == pending.verified.command_fingerprint
        kept = await scenario.pending()
        assert kept.attempts == pending.attempts + 1
        assert kept.stage == "sign"
        assert scenario.back_offs[0] == POLICY.backoff_for(pending.attempts)
        assert not scenario.engine.running
        assert not scenario.running_at_signing

        scenario.store.commit_verified_terminal_outcome = commit
        await scenario.run_background_attempts(1)
        assert scenario.running_at_signing == [False]
        assert scenario.engine.events == []
        assert await scenario.pending() is None
        assert _applied_row(scenario.database)["observed_status"] == "quarantined"
        assert await scenario.store.list_recoverable_desired_command_identities() == ()
        assert [
            (fact["outcome"], fact["lifecycle_state"])
            for fact in _lifecycle_facts(scenario.database)
            if fact["command_fingerprint"] == pending.verified.command_fingerprint
        ] == [("conflict", "stopped")]
    finally:
        await scenario.close()


@pytest.mark.asyncio
async def test_redelivery_restarts_a_missing_conflict_worker_before_ack(tmp_path):
    scenario, pending, _, commit = await _restart_with_unsigned_conflict(tmp_path)
    try:
        await scenario.coordinator.close_pending_stops()
        assert not scenario.coordinator.pending_stop_in_progress(scenario.instance)
        scenario.store.commit_verified_terminal_outcome = commit
        delivery = _Delivery(delivered_count=1, delivery_id="redelivered")
        ack = delivery.ack

        async def acknowledge():
            assert scenario.coordinator.pending_stop_in_progress(scenario.instance)
            assert (await scenario.pending()).delivery_id == pending.delivery_id
            await ack()

        delivery.ack = acknowledge
        await scenario.coordinator.process(delivery)
        assert delivery.events[-1] == "ack"
        await scenario.run_background_attempts(1)
        assert await scenario.pending() is None
        assert scenario.running_at_signing == [False]
    finally:
        await scenario.close()


@pytest.mark.asyncio
async def test_restored_conflict_worker_still_waits_for_the_running_node(tmp_path):
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation_without_successor()
    scenario.hold_background()
    try:
        conflicting = await _record_a_stuck_conflict(scenario)
        await scenario.coordinator.close_pending_stops()
        assert scenario.engine.running
        scenario.engine.failing_stops = 1
        _, delivery = await scenario.deliver_once(POLICY.max_deliver + 1)
        assert delivery.events[-1] == "ack"
        await scenario.run_background_attempts(1)
        assert scenario.engine.running
        assert scenario.running_at_signing == []
        assert (await scenario.pending()).stage == "stop"
        await scenario.run_background_attempts(1)
        assert not scenario.engine.running
        assert scenario.running_at_signing == [False]
        assert await scenario.pending() is None
        assert [
            fact["outcome"]
            for fact in _lifecycle_facts(scenario.database)
            if fact["command_fingerprint"] == conflicting.command_fingerprint
        ] == ["conflict"]
    finally:
        await scenario.close()


@pytest.mark.asyncio
async def test_newer_command_cancels_restarted_conflict_without_signing_it(tmp_path):
    scenario, pending, _, commit = await _restart_with_unsigned_conflict(tmp_path)
    try:
        worker = scenario.pending_task()
        assert worker is not None and not worker.done()
        scenario.store.commit_verified_terminal_outcome = commit
        _, _, newer = _verified_command(mutate_event=_next_generation)
        await scenario._record(newer, "activation-2", "e")
        scenario.use_intake(_ScriptedIntake(newer))
        scenario.read_answers(None)
        result, _ = await scenario.deliver_once(1)
        assert result.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
        assert worker.done()
        assert await scenario.pending() is None
        assert not scenario.running_at_signing
        assert not any(
            fact["command_fingerprint"] == pending.verified.command_fingerprint
            for fact in _lifecycle_facts(scenario.database)
        )
        assert scenario.facts_for(2) == [("applied", "running")]
    finally:
        await scenario.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("column", "corrupt"),
    [
        ("canonical_command", "{unreadable-command"),
        ("verification_receipt", "{unreadable-receipt"),
        ("verification_receipt", b"\xff"),
        ("exact_event_bytes", b"unreadable-event"),
        ("exact_event_bytes", "unreadable-text"),
        ("attempts", "unreadable-count"),
        ("running_generation", 1.5),
    ],
)
async def test_restart_isolates_one_unreadable_refusal_and_keeps_the_other_instance(
    tmp_path, column, corrupt
):
    from custos.cli._daemon import _start_command_intake
    from tests.test_runner_command_runtime_failure_modes import (
        SECOND_INSTANCE,
        _InstanceCapability,
        _lifecycle_command,
    )

    previous = _PendingScenario(tmp_path)
    await previous.start_first_generation_without_successor()
    previous.hold_background()
    conflict = await _record_a_stuck_conflict(previous)
    await previous.close()

    other = _lifecycle_command("running", 1, instance=SECOND_INSTANCE)
    await previous._record(other, "other-activation", "d")
    await previous.store.record_refusal_pending_stop(
        delivery_id="other-delivery",
        verified=other,
        outcome="retry_exhausted",
        reason_code="other-refusal",
        stage="stop",
        attempts=5,
    )
    with sqlite3.connect(previous.database) as connection:
        value_sql = "CAST(? AS TEXT)" if corrupt == b"\xff" else "?"
        connection.execute(
            f"UPDATE runner_refusal_pending_stop SET {column}={value_sql} WHERE deployment_instance_id=?",
            (corrupt, str(previous.instance)),
        )
    scenario = _PendingScenario(tmp_path)
    scenario.first = previous.first
    scenario.coordinator = scenario._coordinator(conflict)
    scheduled = []

    def capture(commands, *, before_running):
        assert callable(before_running)
        scheduled.extend(commands)

    scenario.coordinator.schedule_recoveries = capture
    capability = _InstanceCapability(
        {
            item.command.deployment_instance_id: item.command.deployment_spec_digest
            for item in (previous.first, other)
        }
    )

    try:
        with capture_logs() as logs:
            await _start_command_intake(
                state_store=scenario.store,
                command_runtime=scenario.coordinator,
                capability=capability,
                control_consumer=None,
                clients={},
                enabled_modes=(),
                stop=asyncio.Event(),
            )
        assert [item.command.deployment_instance_id for item in scheduled] == [SECOND_INSTANCE]
        (unreadable,) = _events(logs, "refusal_pending_stop_unreadable")
        assert unreadable["deployment_instance_id"] == str(scenario.instance)
        assert unreadable["log_level"] == "error"
        assert "unreadable-" not in str(logs)
        (skipped,) = _events(logs, "durable_command_recovery_skipped")
        assert skipped["reason"] == "refusal_pending_stop_unreadable"
        assert scenario.pending_task() is None
        assert await scenario.store.load_refusal_pending_stop(SECOND_INSTANCE) is None
        result, delivery = await scenario.deliver_once(1)
        assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
        assert delivery.events[-1].startswith("nak:")
        assert "ack" not in delivery.events
        assert scenario.running_at_signing == []
        assert scenario.engine.events == []
        assert _pending_rows(scenario.database) == [(1, "conflict", "stop")]
        with sqlite3.connect(scenario.database) as connection:
            stored = f"CAST({column} AS BLOB)" if corrupt == b"\xff" else column
            assert connection.execute(
                f"SELECT {stored} FROM runner_refusal_pending_stop"
            ).fetchone() == (corrupt,)
    finally:
        await scenario.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage",
    ["missing_identity", "contradictory_identity", "foreign_copy", "invalid_id", "table_missing"],
)
async def test_restart_stops_when_a_pending_refusal_cannot_be_attributed(tmp_path, damage):
    from custos.cli._daemon import _start_command_intake
    from custos.core.runner_fact import RunnerStateDurabilityError

    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation_without_successor()
    scenario.hold_background()
    await _record_a_stuck_conflict(scenario)
    await scenario.close()
    with sqlite3.connect(scenario.database) as connection:
        if damage == "table_missing":
            connection.execute("ALTER TABLE runner_refusal_pending_stop RENAME TO unavailable")
        elif damage == "missing_identity":
            connection.execute(
                "UPDATE runner_refusal_pending_stop SET canonical_command='{}', exact_event_bytes=X'00'"
            )
        elif damage == "foreign_copy":
            connection.execute(
                """UPDATE runner_refusal_pending_stop
                   SET canonical_command=json_set(canonical_command, '$.tenant_id', 'other')"""
            )
        elif damage == "invalid_id":
            connection.execute(
                "UPDATE runner_refusal_pending_stop SET deployment_instance_id='invalid'"
            )
        else:
            connection.execute(
                "UPDATE runner_refusal_pending_stop SET deployment_instance_id=?",
                ("20000000-0000-4000-8000-0000000000b2",),
            )
    subscribed = []

    class Client:
        async def subscribe_control(self):
            subscribed.append(True)
            pytest.fail("unattributed pending refusal must stop startup before subscription")

    error = sqlite3.OperationalError if damage == "table_missing" else RunnerStateDurabilityError
    with pytest.raises(error):
        await _start_command_intake(
            state_store=scenario.store,
            command_runtime=scenario.coordinator,
            capability=None,
            control_consumer=None,
            clients={"sandbox": Client()},
            enabled_modes=("sandbox",),
            stop=asyncio.Event(),
        )
    assert subscribed == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("column", "sql_value"),
    [
        ("verification_receipt", "CAST(X'FF' AS TEXT)"),
        ("canonical_command", "CAST(X'FF' AS TEXT)"),
        ("reason_code", "CAST(X'FF' AS TEXT)"),
        ("delivery_id", "''"),
        ("reason_code", "'   '"),
        ("delivery_id", "X'00'"),
        ("reason_code", "X'FF'"),
    ],
)
async def test_restart_never_clears_a_damaged_exhausted_refusal(tmp_path, column, sql_value):
    from custos.cli._daemon import _settle_refusal_pending_stops

    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.hold_background()
    await scenario.reach_boundary_with_a_stuck_stop()
    await scenario.close()
    with sqlite3.connect(scenario.database) as connection:
        connection.execute(f"UPDATE runner_refusal_pending_stop SET {column}={sql_value}")
    held = await _settle_refusal_pending_stops(scenario.store, scenario.coordinator)
    assert held == {str(scenario.instance): "refusal_pending_stop_unreadable"}
    assert scenario.pending_task() is None
    assert _pending_rows(scenario.database) == [(2, "retry_exhausted", "stop")]


@pytest.mark.asyncio
async def test_intake_cannot_supersede_or_sign_away_a_damaged_conflict(tmp_path):
    from custos.cli._daemon import _start_command_intake
    from custos.core.runner_command_intake import CommandIntakeCoordinator
    from tests.test_runner_fact_store import _command_authenticator

    previous = _PendingScenario(tmp_path)
    await previous.start_first_generation_without_successor()
    previous.hold_background()
    conflict = await _record_a_stuck_conflict(previous)
    await previous.close()
    with sqlite3.connect(previous.database) as connection:
        connection.execute("UPDATE runner_refusal_pending_stop SET verification_receipt='{'")

    scenario = _PendingScenario(tmp_path)
    scenario.first = previous.first
    scenario.coordinator = scenario._coordinator(conflict)
    scenario.use_intake(
        CommandIntakeCoordinator(
            authenticator=_command_authenticator(), durability=scenario.store, policy=POLICY
        )
    )
    scheduled = []
    scenario.coordinator.schedule_recoveries = scheduled.extend
    try:
        await _start_command_intake(
            state_store=scenario.store,
            command_runtime=scenario.coordinator,
            capability=None,
            control_consumer=None,
            clients={},
            enabled_modes=(),
            stop=asyncio.Event(),
        )
        assert scheduled == []
        before = _lifecycle_facts(scenario.database)
        deliveries = []
        for index, (mutate, count) in enumerate(
            [
                (_next_generation, 1),
                (_conflicting, POLICY.max_deliver),
                (_next_generation, POLICY.max_deliver + 1),
            ]
        ):
            raw, subject, _ = _verified_command(mutate_event=mutate)
            delivery = _Delivery(
                subject=subject, data=raw, delivered_count=count, delivery_id=f"kept-{index}"
            )
            await scenario.coordinator.process(delivery)
            deliveries.append(delivery.events)
        with sqlite3.connect(scenario.database) as connection:
            assert connection.execute(
                "SELECT generation,command_fingerprint FROM desired_deployments WHERE deployment_instance_id=?",
                (str(scenario.instance),),
            ).fetchone() == (1, scenario.first.command_fingerprint)
        assert _pending_rows(scenario.database) == [(1, "conflict", "stop")]
        assert _lifecycle_facts(scenario.database) == before
        assert scenario.engine.events == []
        assert not scenario.running_at_signing
        for events in deliveries:
            assert events[-1].startswith("nak:")
            assert not {"ack", "term"}.intersection(events)
    finally:
        await scenario.close()


# --- the other paths that sign stopped ------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("lifecycle_state", ["stopped", "paused", "archived"])
async def test_an_exhausted_non_running_command_stops_the_node_before_it_is_signed(
    tmp_path, lifecycle_state
) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation_without_successor()
    _, _, command = _verified_command(mutate_event=_non_running(lifecycle_state))
    await scenario._record(command, "activation-2", "e")
    scenario.second = command
    scenario.use_intake(_ScriptedIntake(command))
    # Every attempt to apply it fails, as a stop whose shutdown policy times out does.
    scenario.engine.failing_stops = POLICY.max_deliver

    for attempt in range(1, POLICY.max_deliver):
        result, _ = await scenario.deliver_once(attempt)
        assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
        assert scenario.engine.running is True
        assert scenario.supervised_generation == 1
    result, _ = await scenario.deliver_once(POLICY.max_deliver)

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert scenario.engine.running is False
    assert scenario.running_at_signing == [False]
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    await scenario.close()


@pytest.mark.asyncio
async def test_an_exhausted_stop_whose_node_cannot_be_stopped_is_not_signed(tmp_path) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation_without_successor()
    scenario.hold_background()
    _, _, command = _verified_command(mutate_event=_non_running("stopped"))
    await scenario._record(command, "activation-2", "e")
    scenario.second = command
    scenario.use_intake(_ScriptedIntake(command))
    scenario.engine.failing_stops = 1_000

    for attempt in range(1, POLICY.max_deliver):
        await scenario.deliver_once(attempt)
    result, delivery = await scenario.deliver_once(POLICY.max_deliver)

    assert result.status is RunnerCommandRuntimeStatus.DEFERRED_AWAITING_REFUSAL_STOP
    assert "ack" in delivery.events
    assert scenario.engine.running is True
    assert scenario.supervised_generation == 1
    assert scenario.second_generation_facts() == []
    assert str((await scenario.pending()).verified.command.lifecycle_state) == "stopped"
    await scenario.close()


@pytest.mark.asyncio
async def test_a_conflict_stops_the_running_node_before_it_is_signed(tmp_path) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation_without_successor()
    _, _, conflicting = _verified_command(mutate_event=_conflicting)
    scenario.use_intake(
        _ScriptedIntake(
            conflicting,
            status=CommandIntakeStatus.PENDING_STOPPED_OUTCOME,
            reason_code="same_generation_different_exact_bytes",
            pending_outcome=CommandTerminalOutcome.CONFLICT,
        )
    )

    result, delivery = await scenario.deliver_once(1)

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert result.reason_code == "same_generation_different_exact_bytes"
    assert delivery.events[-1] == "term"
    assert scenario.engine.events == ["stop"]
    assert scenario.running_at_signing == [False]
    assert scenario.supervised_generation is None
    conflict_facts = [
        (fact["outcome"], fact["lifecycle_state"])
        for fact in _lifecycle_facts(scenario.database)
        if fact["command_fingerprint"] == conflicting.command_fingerprint
    ]
    assert conflict_facts == [("conflict", "stopped")]
    assert _applied_row(scenario.database)["observed_status"] == "quarantined"
    await scenario.close()


@pytest.mark.asyncio
async def test_an_exhausted_intake_stops_the_earlier_generation_before_it_is_signed(
    tmp_path,
) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.use_intake(
        _ScriptedIntake(
            scenario.second,
            status=CommandIntakeStatus.PENDING_STOPPED_OUTCOME,
            reason_code="desired_record_failed",
            pending_outcome=CommandTerminalOutcome.RETRY_EXHAUSTED,
        )
    )

    result, delivery = await scenario.deliver_once(POLICY.max_deliver)

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert delivery.events[-1] == "term"
    assert scenario.engine.events == ["stop"]
    assert scenario.running_at_signing == [False]
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    await scenario.close()


@pytest.mark.asyncio
async def test_an_exhausted_intake_that_cannot_be_committed_leaves_the_node_running(
    tmp_path,
) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    # The third generation never reached the store: its refusal cannot be committed,
    # so stopping the running generation for it would only take that one down.
    _, _, third = _verified_command(
        mutate_event=lambda event: (_next_generation(event), _next_generation(event))
    )
    scenario.use_intake(
        _ScriptedIntake(
            third,
            status=CommandIntakeStatus.PENDING_STOPPED_OUTCOME,
            reason_code="desired_record_failed",
            pending_outcome=CommandTerminalOutcome.RETRY_EXHAUSTED,
        )
    )

    with capture_logs() as logs:
        result, delivery = await scenario.deliver_once(POLICY.max_deliver)

    assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
    assert delivery.events[-1].startswith("nak")
    assert scenario.engine.events == []
    assert scenario.engine.running is True
    assert scenario.supervised_generation == 1
    (refused,) = _events(logs, "refusal_not_committable")
    assert refused["log_level"] == "error"
    await scenario.close()


@pytest.mark.asyncio
async def test_a_refused_recovery_whose_node_still_runs_is_not_signed(tmp_path) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.hold_background()
    scenario.engine.failing_stops = 1_000

    with capture_logs() as logs:
        await scenario.coordinator._report_recovery_failure(
            scenario.second, StrategyReleaseResolutionRejected("release refused")
        )

    assert scenario.engine.running is True
    assert scenario.second_generation_facts() == []
    pending = await scenario.pending()
    assert pending.verified.command.generation == 2
    assert pending.delivery_id.startswith("startup-recovery:")
    assert _events(logs, "replaced_generation_stop_stuck")
    await scenario.close()


@pytest.mark.asyncio
async def test_a_refused_recovery_stops_the_node_before_it_is_signed(tmp_path) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()

    await scenario.coordinator._report_recovery_failure(
        scenario.second, StrategyReleaseResolutionRejected("release refused")
    )

    assert scenario.engine.events == ["stop"]
    assert scenario.engine.running is False
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    await scenario.close()


# --- supervision around the refusal ---------------------------------------------


@pytest.mark.asyncio
async def test_a_refusal_with_no_node_left_still_ends_the_earlier_supervision(tmp_path) -> None:
    scenario = _PendingScenario(
        tmp_path,
        release_resolver=_Resolver(StrategyReleaseResolutionRejected("release refused")),
    )
    await scenario.start_first_generation()
    # The node is gone, but its supervision has not seen it end yet.
    scenario.engine.running = False
    assert scenario.supervised_generation == 1

    result = await scenario.deliver()

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert scenario.engine.events == []
    assert scenario.supervised_generation is None
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    await scenario.close()


@pytest.mark.asyncio
async def test_a_new_generation_failing_after_the_old_one_stopped_is_not_watched_as_the_old_one(
    tmp_path,
) -> None:
    engine = _GenerationEngine()
    scenario = _PendingScenario(tmp_path, engine=engine)
    await scenario.start_first_generation()
    engine.generation = 1
    scenario.read_answers(None)
    engine.fail_ready_for = {2}
    engine.fail_stop_of = {2}

    with capture_logs() as logs:
        result, _ = await scenario.deliver_once(1)
        await asyncio.sleep(0.01)

    assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
    assert engine.running is True and engine.generation == 2
    assert scenario.supervised_generation is None
    (unsupervised,) = _events(logs, "replacement_node_unsupervised")
    assert unsupervised["log_level"] == "error"
    assert unsupervised["node_generation"] == 2
    await scenario.close()


@pytest.mark.asyncio
async def test_a_replacement_failing_once_the_old_node_is_gone_does_not_watch_it_again(
    tmp_path,
) -> None:
    engine = _GenerationEngine()
    scenario = _PendingScenario(tmp_path, engine=engine)
    await scenario.start_first_generation()
    engine.generation = 1
    scenario.read_answers(None)
    engine.fail_deploy_for = {2}

    result, _ = await scenario.deliver_once(1)

    assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
    assert engine.events == ["stop", "deploy_unavailable"]
    assert engine.running is False
    assert scenario.supervised_generation is None
    await scenario.close()


@pytest.mark.asyncio
async def test_a_running_node_without_supervision_is_still_stopped_before_signing(
    tmp_path,
) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    await scenario.coordinator._suspend_engine_supervision(scenario.instance)
    scenario.read_answers(REJECTED)

    result = await scenario.deliver()

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert scenario.engine.events == ["stop"]
    assert scenario.running_at_signing == [False]
    await scenario.close()


# --- the stop before a refusal is bounded and keeps the delivery alive -----------


def _bounded_config(seconds: float) -> EngineLifecycleConfig:
    return EngineLifecycleConfig(
        readiness_timeout_secs=1,
        restart_budget=2,
        restart_backoff_initial_secs=0.001,
        restart_backoff_max_secs=0.001,
        refusal_stop_timeout_secs=seconds,
    )


@pytest.mark.asyncio
async def test_a_stop_that_never_returns_is_a_failed_stop_once_its_bound_passes(tmp_path) -> None:
    scenario = _PendingScenario(tmp_path, config=_bounded_config(0.05))
    await scenario.start_first_generation()
    scenario.read_answers(REJECTED)
    never = asyncio.Event()

    async def hanging_stop(instance):
        scenario.engine.events.append("stop")
        await never.wait()

    scenario.engine.stop = hanging_stop

    with capture_logs() as logs:
        result, _ = await asyncio.wait_for(scenario.deliver_once(1), 2)

    assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
    (failed,) = _events(logs, "replaced_generation_stop_failed")
    assert failed["error_type"] == "TimeoutError"
    assert scenario.second_generation_facts() == []
    assert scenario.supervised_generation == 1
    await scenario.close()


@pytest.mark.asyncio
async def test_the_stop_before_a_refusal_renews_the_delivery(tmp_path) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.read_answers(REJECTED)
    plain_stop = scenario.engine.stop

    delivery = _Delivery(delivered_count=1, delivery_id="delivery-gen2-1")
    renewals_during_stop = []

    async def slow_stop(instance):
        # Earlier phases can renew this same delivery before the engine starts stopping.
        start = len(delivery.events)
        await scenario.until(lambda: delivery.events[start:].count("in_progress") >= 2)
        renewals_during_stop.extend(delivery.events[start:])
        await plain_stop(instance)

    scenario.engine.stop = slow_stop

    try:
        result = await scenario.coordinator.process(delivery)
        assert renewals_during_stop.count("in_progress") >= 2
        assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
        assert delivery.events[-1] == "term"
    finally:
        await scenario.close()


@pytest.mark.asyncio
async def test_a_node_left_to_its_background_reap_is_a_failed_stop(tmp_path) -> None:
    engine = _BoundaryEngine()
    scenario = _PendingScenario(tmp_path, engine=engine, config=_bounded_config(1.0))
    await scenario.start_first_generation()
    scenario.read_answers(REJECTED)

    with capture_logs() as logs:
        result, _ = await asyncio.wait_for(scenario.deliver_once(1), 2)

    assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
    assert engine.events == ["stop_at_boundary"]
    (failed,) = _events(logs, "replaced_generation_stop_failed")
    assert failed["error_type"] == "node_still_reaping"
    assert scenario.second_generation_facts() == []
    engine.reap.set_result(datetime.now(UTC))
    await scenario.close()


# --- commands the runner cannot yet sign for --------------------------------------


@pytest.mark.asyncio
async def test_a_replacement_kept_for_its_binding_while_the_node_runs_is_an_error(
    tmp_path,
) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.coordinator._capability_binding = lambda verified: (
        "deployment_spec_digest_unbound" if verified.command.generation == 2 else None
    )

    with capture_logs() as logs:
        result, delivery = await scenario.deliver_once(1)

    assert result.status is RunnerCommandRuntimeStatus.DEFERRED_AWAITING_BINDING
    assert [event for event in delivery.events if event != "in_progress"] == ["ack"]
    (deferred,) = _events(logs, "runner_command_deferred_while_node_runs")
    assert deferred["log_level"] == "error"
    assert deferred["window_ends_at"] == "process_restart"
    assert deferred["generation"] == 2
    await scenario.close()


@pytest.mark.asyncio
async def test_a_refusal_the_contract_cannot_sign_yet_is_recorded_and_signed_in_the_background(
    tmp_path,
) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.hold_background()
    scenario.read_answers(REJECTED)
    signing = scenario.store.commit_verified_terminal_outcome
    refusals = {"left": 2}

    async def refuse_then_sign(**kwargs):
        if refusals["left"]:
            refusals["left"] -= 1
            raise RunnerFactContractError("instance is not bound by the runner capability")
        return await signing(**kwargs)

    scenario.store.commit_verified_terminal_outcome = refuse_then_sign

    with capture_logs() as logs:
        result, delivery = await scenario.deliver_once(1)

    assert result.status is RunnerCommandRuntimeStatus.DEFERRED_AWAITING_REFUSAL_STOP
    assert "ack" in delivery.events
    assert scenario.engine.running is False
    pending = await scenario.pending()
    assert pending.stage == "sign"
    (failed,) = _events(logs, "refusal_signing_failed")
    assert failed["log_level"] == "error"

    scenario.release_back_off.set()
    await scenario.until(lambda: scenario.pending_task() is None)

    assert await scenario.pending() is None
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    assert scenario.engine.events.count("stop") == 1
    await scenario.close()


# --- the store reports a superseded command where it finds one --------------------


@pytest.mark.asyncio
async def test_the_store_reports_a_superseded_command_wherever_it_finds_one(tmp_path) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    # Generation 2 is the desired command now; generation 1 is still the applied one.

    with pytest.raises(RunnerStateSupersededError):
        await scenario.store.record_engine_restart(
            delivery_id="delivery-gen1",
            verified=scenario.first,
            reason_code="zombie_disconnect",
            lease_until_ns=10**20,
        )
    with pytest.raises(RunnerStateSupersededError):
        await scenario.store.commit_verified_command_outcome_and_enqueue_fact(
            delivery_id="delivery-gen1",
            verified=scenario.first,
            outcome="retry_exhausted",
            reason_code="restart_budget_exhausted:zombie_disconnect",
            engine_handle=None,
            observed_status="quarantined",
            lifecycle_state="stopped",
        )
    with pytest.raises(RunnerStateSupersededError):
        await scenario.store.commit_recovered_engine_ready(
            verified=scenario.first,
            engine_handle="handle",
            observed_status="ready",
        )
    await scenario.close()


# --- the background stop's own failure branches -----------------------------------


def _third_generation():
    _, _, third = _verified_command(
        mutate_event=lambda event: (_next_generation(event), _next_generation(event))
    )
    return third


@pytest.mark.asyncio
async def test_a_failed_background_attempt_puts_the_earlier_generation_back_under_supervision(
    tmp_path,
) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.hold_background()
    await scenario.reach_boundary_with_a_stuck_stop()
    scenario.engine.events.clear()

    await scenario.run_background_attempts(1)

    assert scenario.engine.events == ["stop"]
    assert scenario.engine.running is True
    assert scenario.supervised_generation == 1
    assert (await scenario.pending()).attempts == POLICY.max_deliver + 1
    await scenario.close()


@pytest.mark.asyncio
async def test_a_background_attempt_for_a_superseded_refusal_stops_nothing(tmp_path) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.hold_background()
    await scenario.reach_boundary_with_a_stuck_stop()
    # Intake records a newer command before it waits for the instance; the background
    # attempt can find its refusal replaced before that command takes the instance over.
    await scenario._record(_third_generation(), "activation-3", "f")
    scenario.engine.events.clear()

    with capture_logs() as logs:
        await scenario.run_background_attempts(1)

    assert scenario.pending_task() is None
    assert scenario.engine.events == []
    assert scenario.engine.running is True
    assert scenario.supervised_generation == 1
    assert await scenario.pending() is None
    assert scenario.second_generation_facts() == []
    (superseded,) = _events(logs, "refusal_pending_stop_superseded")
    assert superseded["refused_generation"] == 2
    await scenario.close()


@pytest.mark.asyncio
async def test_a_background_refusal_superseded_while_it_stopped_is_dropped_unsigned(
    tmp_path,
) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.hold_background()
    await scenario.reach_boundary_with_a_stuck_stop()
    third = _third_generation()
    plain_stop = scenario.engine.stop

    async def stop_while_a_newer_command_arrives(instance):
        await scenario._record(third, "activation-3", "f")
        scenario.engine.failing_stops = 0
        await plain_stop(instance)

    scenario.engine.stop = stop_while_a_newer_command_arrives

    with capture_logs() as logs:
        await scenario.run_background_attempts(1)

    assert scenario.pending_task() is None
    assert scenario.engine.running is False
    assert await scenario.pending() is None
    assert scenario.second_generation_facts() == []
    assert scenario.running_at_signing == [False]
    assert _events(logs, "refusal_pending_stop_superseded")
    assert _events(logs, "refusal_signing_stuck") == []
    await scenario.close()


@pytest.mark.asyncio
async def test_a_background_attempt_that_raises_does_not_end_the_background_stop(
    tmp_path,
) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.hold_background()
    await scenario.reach_boundary_with_a_stuck_stop()
    keep = scenario.store.record_refusal_pending_stop
    raised = {"count": 0}

    async def fail_once(**kwargs):
        if raised["count"] == 0:
            raised["count"] += 1
            scenario.engine.failing_stops = 0
            raise sqlite3.OperationalError("database is locked")
        return await keep(**kwargs)

    scenario.store.record_refusal_pending_stop = fail_once

    with capture_logs() as logs:
        scenario.release_back_off.set()
        await scenario.until(lambda: scenario.pending_task() is None)

    assert raised["count"] == 1
    (failed,) = _events(logs, "refusal_pending_stop_attempt_failed")
    assert failed["log_level"] == "error"
    assert failed["error_type"] == "OperationalError"
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    assert await scenario.pending() is None
    await scenario.close()


@pytest.mark.asyncio
async def test_a_refused_recovery_whose_signing_fails_is_kept_and_signed_in_the_background(
    tmp_path,
) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.hold_background()
    commit_refusal = scenario.supervisor.commit_refusal
    failures = {"left": 1}

    async def flaky_commit_refusal(**kwargs):
        if failures["left"]:
            failures["left"] -= 1
            raise sqlite3.OperationalError("database is locked")
        return await commit_refusal(**kwargs)

    scenario.supervisor.commit_refusal = flaky_commit_refusal

    await scenario.coordinator._report_recovery_failure(
        scenario.second, StrategyReleaseResolutionRejected("release refused")
    )

    assert scenario.engine.running is False
    assert scenario.second_generation_facts() == []
    pending = await scenario.pending()
    assert pending is not None and pending.stage == "sign"

    scenario.release_back_off.set()
    await scenario.until(lambda: scenario.pending_task() is None)

    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    assert await scenario.pending() is None
    await scenario.close()


# --- taking a kept refusal over, and the delivery while supervision ends ------------


@pytest.mark.asyncio
async def test_a_newer_command_that_cannot_be_committed_does_not_take_the_refusal_over(
    tmp_path,
) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.hold_background()
    await scenario.reach_boundary_with_a_stuck_stop()
    background = scenario.pending_task()
    # Its deliveries ran out before intake could record it: it never became desired.
    scenario.use_intake(
        _ScriptedIntake(
            _third_generation(),
            status=CommandIntakeStatus.PENDING_STOPPED_OUTCOME,
            reason_code="desired_record_failed",
            pending_outcome=CommandTerminalOutcome.RETRY_EXHAUSTED,
        )
    )
    scenario.engine.events.clear()

    with capture_logs() as logs:
        result = await scenario.coordinator.process(
            _Delivery(delivered_count=POLICY.max_deliver, delivery_id="delivery-gen3")
        )

    assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
    assert _events(logs, "refusal_pending_stop_handed_over") == []
    assert _events(logs, "refusal_not_committable")
    assert not background.done()
    assert (await scenario.pending()).verified.command.generation == 2
    assert scenario.engine.events == []
    await scenario.close()


@pytest.mark.asyncio
async def test_ending_the_supervision_before_a_refusal_renews_the_delivery(tmp_path) -> None:
    scenario = _PendingScenario(
        tmp_path,
        release_resolver=_Resolver(StrategyReleaseResolutionRejected("release refused")),
    )
    waiting = scenario.engine.wait_terminal

    async def slow_to_cancel(authority):
        # A supervision cancelled in the middle of a restart stops what it deployed
        # first, which takes a while.
        try:
            return await waiting(authority)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)
            raise

    scenario.engine.wait_terminal = slow_to_cancel
    await scenario.start_first_generation()
    scenario.engine.running = False

    result, delivery = await scenario.deliver_once(1)

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert scenario.supervised_generation is None
    assert delivery.events.count("in_progress") >= 2
    assert delivery.events[-1] == "term"
    await scenario.close()


# --- a holder that cannot name its generation -------------------------------------


class _UnnamedGenerationEngine(_GenerationEngine):
    """Reports the instance holding its node without the generation, as an engine
    that cannot tell does; it still refuses a terminal wait for another generation."""

    def node_holder(self) -> EngineNodeHolder | None:
        if not self.running or self.instance is None:
            return None
        return EngineNodeHolder(deployment_instance_id=self.instance, releasing=False)


@pytest.mark.asyncio
async def test_a_new_generation_failing_after_the_old_one_stopped_is_not_watched_even_unnamed(
    tmp_path,
) -> None:
    engine = _UnnamedGenerationEngine()
    scenario = _PendingScenario(tmp_path, engine=engine)
    await scenario.start_first_generation()
    engine.generation = 1
    scenario.read_answers(None)
    engine.fail_ready_for = {2}
    engine.fail_stop_of = {2}

    with capture_logs() as logs:
        result, _ = await scenario.deliver_once(1)
        await asyncio.sleep(0.01)

    assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
    assert engine.running is True and engine.generation == 2
    assert scenario.supervised_generation is None
    (unsupervised,) = _events(logs, "replacement_node_unsupervised")
    assert unsupervised["log_level"] == "error"
    assert unsupervised["supervised_generation"] == 1
    # close() asserts that no supervision failed, which would end the runner.
    await scenario.close()


# --- a node that is gone before its stop had closed the position ----------------------


class _CutShortEngine(_GenerationEngine):
    """Its node's run ends while the first stop is closing the position. As
    NtTradingNodeHost, it remembers that until a later run is ready, and the stops after
    that one find no node and return."""

    def __init__(self) -> None:
        super().__init__()
        self.unfinished = False

    async def stop(self, instance):
        if self.running and self.generation == 1:
            self.events.append("stop")
            self.running, self.unfinished = False, True
            raise EngineFlattenUnfinished
        await super().stop(instance)

    async def wait_ready(self, authority, *, timeout_secs):
        receipt = await super().wait_ready(authority, timeout_secs=timeout_secs)
        self.unfinished = False
        return receipt

    def flatten_unfinished(self, instance) -> bool:
        return self.unfinished and instance == self.instance


@pytest.mark.asyncio
@pytest.mark.parametrize("lifecycle_state", ["stopped", "paused", "archived"])
async def test_a_command_that_closed_nothing_is_never_applied(tmp_path, lifecycle_state) -> None:
    """The stop after the one that failed succeeds, for there is nothing left to stop. It is
    no reason to record the instance as stopped the way its policy asks."""
    scenario = await _non_running_scenario(tmp_path, lifecycle_state, engine=_CutShortEngine())

    with capture_logs() as logs:
        for attempt in range(1, POLICY.max_deliver):
            result, _ = await scenario.deliver_once(attempt)
            assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
            assert scenario.second_generation_facts() == []
        result, _ = await scenario.deliver_once(POLICY.max_deliver)

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert result.reason_code == (
        "retry_exhausted:runtime_dependency_unavailable:flatten_unfinished"
    )
    # Not applied, and nothing of the instance runs, which is what the refusal says.
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    assert scenario.running_at_signing == [False]
    incomplete = _events(logs, "engine_stop_incomplete")
    assert {event["reason_code"] for event in incomplete} == {"flatten_unfinished"}
    assert len(incomplete) == POLICY.max_deliver
    await scenario.close()


@pytest.mark.asyncio
async def test_a_replacement_still_starts_after_a_flatten_that_was_not_finished(tmp_path) -> None:
    """Its start is what guards the position the earlier generation left."""
    scenario = _PendingScenario(tmp_path, engine=_CutShortEngine())
    await scenario.start_first_generation()
    scenario.read_answers(None)

    first, _ = await scenario.deliver_once(1)
    second, _ = await scenario.deliver_once(2)

    assert first.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
    assert first.reason_code == "runtime_dependency_unavailable:flatten_unfinished"
    assert second.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
    assert scenario.engine.running and scenario.engine.generation == 2
    assert scenario.second_generation_facts() == [("applied", "running")]
    await scenario.close()


# --- pause, archive and replacement stops are bounded too ---------------------------


_KIND = {"paused": "pause", "archived": "archive", "stopped": "stop"}


async def _non_running_scenario(tmp_path, lifecycle_state: str, *, engine=None, config=None):
    scenario = _PendingScenario(tmp_path, engine=engine, config=config)
    await scenario.start_first_generation_without_successor()
    _, _, command = _verified_command(mutate_event=_non_running(lifecycle_state))
    await scenario._record(command, "activation-2", "e")
    scenario.second = command
    scenario.use_intake(_ScriptedIntake(command))
    return scenario


@pytest.mark.asyncio
@pytest.mark.parametrize("lifecycle_state", ["paused", "archived"])
async def test_a_pause_or_archive_whose_node_is_left_to_its_reap_is_retried_not_waited_for(
    tmp_path, lifecycle_state
) -> None:
    engine = _BoundaryEngine()
    scenario = await _non_running_scenario(
        tmp_path, lifecycle_state, engine=engine, config=_bounded_config(1.0)
    )

    try:
        with capture_logs() as logs:
            result, delivery = await asyncio.wait_for(scenario.deliver_once(1), 2)

        assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
        assert delivery.events[-1].startswith("nak")
        assert engine.events == ["stop_at_boundary"]
        assert scenario.supervised_generation == 1
        assert scenario.second_generation_facts() == []
        (incomplete,) = _events(logs, "engine_stop_incomplete")
        assert incomplete["log_level"] == "error"
        assert incomplete["command_kind"] == _KIND[lifecycle_state]
        assert incomplete["reason_code"] == "node_still_reaping"
        assert incomplete["generation"] == 2
        assert incomplete["delivered_count"] == 1
    finally:
        if engine.reap is not None and not engine.reap.done():
            engine.reap.set_result(datetime.now(UTC))
    await scenario.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("lifecycle_state", ["paused", "archived", "stopped"])
async def test_a_non_running_command_whose_stop_never_returns_is_retried_once_its_bound_passes(
    tmp_path, lifecycle_state
) -> None:
    scenario = await _non_running_scenario(tmp_path, lifecycle_state, config=_bounded_config(0.05))
    never = asyncio.Event()

    async def hanging_stop(instance):
        scenario.engine.events.append("stop")
        await never.wait()

    scenario.engine.stop = hanging_stop

    with capture_logs() as logs:
        result, delivery = await asyncio.wait_for(scenario.deliver_once(1), 2)

    assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
    assert delivery.events[-1].startswith("nak:")
    assert not {"ack", "term"}.intersection(delivery.events)
    assert scenario.second_generation_facts() == []
    assert scenario.supervised_generation == 1
    (incomplete,) = _events(logs, "engine_stop_incomplete")
    assert incomplete["reason_code"] == "stop_timeout"
    assert incomplete["command_kind"] == _KIND[lifecycle_state]
    await scenario.close()


@pytest.mark.asyncio
async def test_stop_in_flight_without_a_holder_cannot_be_refused_as_stopped(tmp_path):
    scenario = await _non_running_scenario(tmp_path, "stopped", config=_bounded_config(0.05))
    scenario.hold_background()
    scenario.engine.running = False
    result = asyncio.get_running_loop().create_future()
    reap = asyncio.get_running_loop().create_future()

    async def preparing_stop(verified):
        assert verified is scenario.second
        return await asyncio.shield(result)

    scenario.engine.stop_at_signed_boundary = preparing_stop
    try:
        assert scenario.engine.node_holder() is None
        outcome, delivery = await asyncio.wait_for(scenario.deliver_once(POLICY.max_deliver), 2)
        assert outcome.status is RunnerCommandRuntimeStatus.DEFERRED_AWAITING_REFUSAL_STOP
        assert delivery.events[-1] == "ack"
        assert scenario.second_generation_facts() == []
        await scenario.run_background_attempts(1)
        assert scenario.running_at_signing == []
        result.set_result(
            EngineStopBoundary(
                stop_requested_at=datetime.now(UTC),
                node_was_running=True,
                stopped_gracefully=False,
                run_task_failed=False,
                reaped=False,
                stop_effective_at=None,
                reap=reap,
            )
        )
        await scenario.run_background_attempts(1)
        assert scenario.running_at_signing == []
        assert (await scenario.pending()).stage == "stop"
        reap.set_result(datetime.now(UTC))
        await scenario.run_background_attempts(1)
        assert scenario.running_at_signing == [False]
        assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
        assert await scenario.pending() is None
    finally:
        if not result.done():
            result.cancel()
        if not reap.done():
            reap.cancel()
        await scenario.close()


@pytest.mark.asyncio
async def test_a_hung_stop_at_exhaustion_keeps_the_node_supervised_and_unsigned(tmp_path):
    scenario = await _non_running_scenario(tmp_path, "stopped", config=_bounded_config(0.05))
    scenario.hold_background()
    can_finish = asyncio.Event()
    stop = scenario.engine.stop

    async def blocked(instance):
        await can_finish.wait()
        await stop(instance)

    scenario.engine.stop = blocked
    try:
        with capture_logs() as logs:
            result, delivery = await asyncio.wait_for(scenario.deliver_once(POLICY.max_deliver), 2)
        assert result.status is RunnerCommandRuntimeStatus.DEFERRED_AWAITING_REFUSAL_STOP
        assert delivery.events[-1] == "ack"
        assert (await scenario.pending()).stage == "stop"
        assert scenario.supervised_generation == 1
        assert scenario.engine.running
        assert scenario.running_at_signing == []
        assert scenario.second_generation_facts() == []
        (incomplete,) = _events(logs, "engine_stop_incomplete")
        assert incomplete["command_kind"] == "stop"
        assert incomplete["reason_code"] == "stop_timeout"
        can_finish.set()
        await scenario.run_background_attempts(1)
        assert not scenario.engine.running
        assert scenario.running_at_signing == [False]
        assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
        assert await scenario.pending() is None
    finally:
        can_finish.set()
        await scenario.close()


@pytest.mark.asyncio
async def test_a_replacement_whose_earlier_node_is_left_to_its_reap_is_retried_not_deployed(
    tmp_path,
) -> None:
    engine = _BoundaryEngine()
    scenario = _PendingScenario(tmp_path, engine=engine, config=_bounded_config(1.0))
    await scenario.start_first_generation()
    scenario.read_answers(None)

    try:
        with capture_logs() as logs:
            result, _ = await asyncio.wait_for(scenario.deliver_once(1), 2)

        assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
        assert engine.events == ["stop_at_boundary"]
        assert scenario.supervised_generation == 1
        assert scenario.second_generation_facts() == []
        (incomplete,) = _events(logs, "engine_stop_incomplete")
        assert incomplete["command_kind"] == "replacement"
        assert incomplete["reason_code"] == "node_still_reaping"
        assert incomplete["generation"] == 2
    finally:
        if engine.reap is not None and not engine.reap.done():
            engine.reap.set_result(datetime.now(UTC))
    await scenario.close()


@pytest.mark.asyncio
async def test_a_stuck_pause_leaves_the_control_channel_free_for_the_next_command(
    tmp_path,
) -> None:
    engine = _BoundaryEngine()
    scenario = await _non_running_scenario(
        tmp_path, "paused", engine=engine, config=_bounded_config(1.0)
    )
    scenario.hold_background()

    try:
        for attempt in range(1, POLICY.max_deliver):
            result, delivery = await asyncio.wait_for(scenario.deliver_once(attempt), 2)
            assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
        result, delivery = await asyncio.wait_for(scenario.deliver_once(POLICY.max_deliver), 2)

        # The pause is kept and acknowledged: it no longer holds the one unacknowledged
        # command the control plane allows per runner.
        assert result.status is RunnerCommandRuntimeStatus.DEFERRED_AWAITING_REFUSAL_STOP
        assert "ack" in delivery.events
        assert not [event for event in delivery.events if event.startswith(("nak", "term"))]
        assert (await scenario.pending()).verified.command.generation == 2

        _, _, stop = _verified_command(
            mutate_event=lambda event: (
                _non_running("stopped")(event),
                _next_generation(event),
            )
        )
        await scenario._record(stop, "activation-3", "f")
        scenario.use_intake(_ScriptedIntake(stop))
        stop_delivery = _Delivery(delivered_count=1, delivery_id="delivery-stop-gen3")

        stopped = await asyncio.wait_for(scenario.coordinator.process(stop_delivery), 2)

        assert stopped.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
        assert stop_delivery.events[-1] == "ack"
        assert await scenario.pending() is None
    finally:
        if engine.reap is not None and not engine.reap.done():
            engine.reap.set_result(datetime.now(UTC))
    await scenario.close()


@pytest.mark.asyncio
async def test_ending_the_supervision_before_a_pause_renews_the_delivery(tmp_path) -> None:
    scenario = _PendingScenario(tmp_path)
    waiting = scenario.engine.wait_terminal

    async def slow_to_cancel(authority):
        try:
            return await waiting(authority)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)
            raise

    scenario.engine.wait_terminal = slow_to_cancel
    await scenario.start_first_generation_without_successor()
    _, _, command = _verified_command(mutate_event=_non_running("paused"))
    await scenario._record(command, "activation-2", "e")
    scenario.second = command
    scenario.use_intake(_ScriptedIntake(command))

    result, delivery = await scenario.deliver_once(1)

    assert result.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
    assert delivery.events.count("in_progress") >= 2
    assert delivery.events[-1] == "ack"
    await scenario.close()


# --- putting a supervision back, after a stop that failed -----------------------


@pytest.mark.asyncio
async def test_a_stop_that_fails_once_the_node_is_gone_does_not_put_its_supervision_back(
    tmp_path,
) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.read_answers(REJECTED)

    async def stops_then_raises(instance):
        scenario.engine.events.append("stop")
        scenario.engine.running = False
        raise RuntimeError("shutdown preserve confirmation timed out")

    scenario.engine.stop = stops_then_raises

    result, _ = await scenario.deliver_once(1)

    assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
    assert scenario.engine.running is False
    # Nothing is left to watch: a supervision put back now would wait on a node that
    # no longer exists.
    assert scenario.supervised_generation is None
    assert scenario.second_generation_facts() == []
    await scenario.close()


@pytest.mark.asyncio
async def test_a_supervision_is_not_put_back_on_a_node_of_another_generation(tmp_path) -> None:
    engine = _GenerationEngine()
    scenario = _PendingScenario(tmp_path, engine=engine)
    await scenario.start_first_generation()
    engine.generation = 1
    context = await scenario.coordinator._suspend_engine_supervision(scenario.instance)
    # The node the engine reports now runs another generation than the one watched.
    engine.generation = 2

    with capture_logs() as logs:
        scenario.coordinator._resume_supervision(context)
        await asyncio.sleep(0.01)

    assert scenario.supervised_generation is None
    (unsupervised,) = _events(logs, "replacement_node_unsupervised")
    assert unsupervised["supervised_generation"] == 1
    assert unsupervised["node_generation"] == 2
    await scenario.close()


# --- a first start whose cleanup cannot stop its node -----------------------------


async def _first_start_scenario(tmp_path, *, engine, config=None):
    scenario = _PendingScenario(tmp_path, engine=engine, config=config)
    await scenario.record_first_generation_only()
    # The first generation's own activation, which a quarantine is committed with.
    scenario.coordinator._artifact_runtime = _ArtifactRuntime()
    return scenario


@pytest.mark.asyncio
async def test_a_first_start_whose_cleanup_stop_fails_is_never_signed_stopped_while_it_runs(
    tmp_path,
) -> None:
    engine = _GenerationEngine()
    scenario = await _first_start_scenario(tmp_path, engine=engine)
    scenario.hold_background()
    # The node starts but never becomes ready, and its stop cannot be confirmed:
    # the host keeps it registered and refuses to deploy the instance again.
    engine.fail_ready_for = {1}
    engine.fail_stop_of = {1}

    statuses = []
    with capture_logs() as logs:
        for attempt in range(1, POLICY.max_deliver + 1):
            result, _ = await asyncio.wait_for(scenario.deliver_once(attempt), 5)
            statuses.append(result.status)

    incomplete = _events(logs, "engine_stop_incomplete")
    assert len(incomplete) == POLICY.max_deliver
    assert all(event["command_kind"] == "start_cleanup" for event in incomplete)
    assert all(event["reason_code"] == "cleanup_stop_failed" for event in incomplete)
    assert statuses == [RunnerCommandRuntimeStatus.RETRY_SCHEDULED] * (POLICY.max_deliver - 1) + [
        RunnerCommandRuntimeStatus.DEFERRED_AWAITING_REFUSAL_STOP
    ]
    assert engine.running is True
    assert scenario.facts_for(1) == []
    assert (await scenario.pending()).verified.command.generation == 1
    # Every refused redeploy is followed by a stop of the instance, handle or not,
    # and nothing is deployed again after a stop that failed; the last stop is the
    # one before the refusal.
    retries = POLICY.max_deliver - 1
    assert engine.events == ["deploy", "stop"] + [
        "deploy_refused_already_deployed",
        "stop",
    ] * retries + ["stop"]
    await scenario.close()


@pytest.mark.asyncio
async def test_a_first_start_cleanup_stop_that_never_returns_is_bounded(tmp_path) -> None:
    engine = _GenerationEngine()
    scenario = await _first_start_scenario(tmp_path, engine=engine, config=_bounded_config(0.05))
    engine.fail_ready_for = {1}
    never = asyncio.Event()

    async def hanging_stop(instance):
        engine.events.append("stop")
        await never.wait()

    engine.stop = hanging_stop

    with capture_logs() as logs:
        result, _ = await asyncio.wait_for(scenario.deliver_once(1), 2)

    assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
    assert engine.running is True
    assert scenario.facts_for(1) == []
    (incomplete,) = _events(logs, "engine_stop_incomplete")
    assert incomplete["command_kind"] == "start_cleanup"
    assert incomplete["reason_code"] == "stop_timeout"
    await scenario.close()


@pytest.mark.asyncio
async def test_a_quarantine_is_not_signed_while_the_instance_still_holds_the_node(
    tmp_path,
) -> None:
    engine = _GenerationEngine()
    scenario = await _first_start_scenario(tmp_path, engine=engine)
    engine.fail_ready_for = {1}
    # Every stop returns, but the node stays: the restart budget runs out with it held.
    engine.stop_leaves_node = True

    with capture_logs() as logs:
        result, _ = await asyncio.wait_for(scenario.deliver_once(1), 5)

    assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
    assert engine.running is True
    assert scenario.facts_for(1) == []
    (incomplete,) = _events(logs, "engine_stop_incomplete")
    assert incomplete["reason_code"] == "node_still_held"
    await scenario.close()


@pytest.mark.asyncio
async def test_a_failed_handover_keeps_the_refusal_and_retries_the_newer_command(
    tmp_path,
) -> None:
    scenario = _PendingScenario(tmp_path)
    await scenario.start_first_generation()
    scenario.hold_background()
    await scenario.reach_boundary_with_a_stuck_stop()
    background = scenario.pending_task()
    third = _third_generation()
    await scenario._record(third, "activation-3", "f")
    scenario.use_intake(_ScriptedIntake(third))
    delete = scenario.store.delete_refusal_pending_stop
    failures = {"left": 1}

    async def fail_once(verified):
        if failures["left"]:
            failures["left"] -= 1
            raise sqlite3.OperationalError("database is locked")
        return await delete(verified)

    scenario.store.delete_refusal_pending_stop = fail_once
    delivery = _Delivery(delivered_count=1, delivery_id="delivery-gen3")

    with capture_logs() as logs:
        result = await scenario.coordinator.process(delivery)

    assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
    assert delivery.events[-1].startswith("nak")
    assert not background.done()
    assert (await scenario.pending()).verified.command.generation == 2
    (failed,) = _events(logs, "refusal_pending_stop_handover_failed")
    assert failed["log_level"] == "error"
    await scenario.close()


@pytest.mark.asyncio
async def test_a_recovery_whose_stop_does_not_finish_reports_it(tmp_path) -> None:
    engine = _BoundaryEngine()
    scenario = _PendingScenario(tmp_path, engine=engine, config=_bounded_config(1.0))
    await scenario.start_first_generation()
    scenario.read_answers(None)

    try:
        with capture_logs() as logs:
            scenario.coordinator.schedule_recovery(scenario.second)
            await scenario.until(lambda: bool(_events(logs, "engine_stop_incomplete")))
        await scenario.coordinator.close_recoveries()

        (incomplete,) = _events(logs, "engine_stop_incomplete")
        assert incomplete["command_kind"] == "replacement"
        assert incomplete["recovery_attempt"] == 1
        assert incomplete["delivered_count"] is None
        assert incomplete["reason_code"] == "node_still_reaping"
    finally:
        if engine.reap is not None and not engine.reap.done():
            engine.reap.set_result(datetime.now(UTC))
    await scenario.close()
