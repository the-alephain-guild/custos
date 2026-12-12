"""A refused replacement generation must leave the instance as it says it does.

Real RunnerStateStore (sqlite), real EngineLifecycleSupervisor and real
RunnerCommandRuntimeCoordinator, driven through ``process()``. The engine stands
in for NtTradingNodeHost: one node per instance, a second deploy is refused while
it runs, and it reports the instance holding its node. The golden command is
sandbox, where the lifecycle takes no venue reading, so the reading is replaced
on the supervisor with one that answers as a live reading would; everything
around it is the production path.

The rule under test: a replacement refused for good stops the generation it was
to replace before the refusal is signed, the refusal says ``stopped`` only when
no node of the instance runs, and a stop that fails is never signed over, is
retried on the next delivery and never stops the runner. A failure that may
still pass keeps the earlier generation running and supervised meanwhile.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from structlog.testing import capture_logs

from custos.artifacts.release_resolver import StrategyReleaseResolutionRejected
from custos.artifacts.runtime import ArtifactRuntimeCapabilityV1
from custos.core.engine_lifecycle import (
    EngineLifecycleBlocked,
    EngineLifecycleConfig,
    EngineLifecycleCredentialRejected,
    EngineLifecycleCredentialUnavailable,
    EngineLifecycleRefused,
    EngineLifecycleSupervisor,
)
from custos.core.engine_protocol import (
    EngineNodeHolder,
    EngineReadinessChecks,
    EngineReadyReceipt,
    EngineTerminalEvent,
)
from custos.core.runner_command_intake import CommandDeliveryPolicy
from custos.core.runner_command_runtime import (
    RunnerCommandRuntimeCoordinator,
    RunnerCommandRuntimeStatus,
)
from tests.test_runner_command_runtime import _ArtifactRuntime, _Delivery, _Intake, _Resolver
from tests.test_runner_fact_store import _runner_fact_store, _verified_command

KEY_A = "fake-replacement-api-key-aaaaaaaa"
KEY_B = "fake-replacement-api-key-bbbbbbbb"
POLICY = CommandDeliveryPolicy(in_progress_interval_seconds=0.01)


class _Engine:
    """One node per instance; a second deploy is refused while it runs."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.running = False
        self.instance: str | None = None
        self.terminal = asyncio.Event()
        self.terminal_event: EngineTerminalEvent | None = None
        # How many of the next stops raise, as a stop whose shutdown policy times out.
        self.failing_stops = 0
        # A stop that returns while the node is still held.
        self.stop_leaves_node = False

    def supports_trading_mode(self, mode):
        return True

    def supports_venue(self, venue, mode):
        return True

    async def deploy(self, spec, credential, artifact):
        if self.running:
            self.events.append("deploy_refused_already_deployed")
            raise RuntimeError("deployment instance already deployed; call stop first")
        self.events.append("deploy")
        self.running = True
        self.instance = str(spec["deployment_instance_id"])
        return "handle"

    async def stop(self, instance):
        self.events.append("stop")
        if self.failing_stops:
            self.failing_stops -= 1
            raise RuntimeError("shutdown preserve confirmation timed out")
        if not self.stop_leaves_node:
            self.running = False

    async def wait_ready(self, authority, *, timeout_secs):
        if not self.running:
            raise RuntimeError("no process-local engine")
        return EngineReadyReceipt.from_authority(
            authority, checks=EngineReadinessChecks.all_ready(), ready_at_ns=1
        )

    async def wait_terminal(self, authority):
        await self.terminal.wait()
        assert self.terminal_event is not None
        return self.terminal_event

    def crash(self, authority) -> None:
        self.running = False
        self.terminal_event = EngineTerminalEvent.from_authority(
            authority, reason_code="zombie_disconnect", retryable=True
        )
        self.terminal.set()


class _NodeEngine(_Engine):
    """Reports which instance holds its node, as NtTradingNodeHost does."""

    def node_holder(self) -> EngineNodeHolder | None:
        if not self.running or self.instance is None:
            return None
        return EngineNodeHolder(deployment_instance_id=self.instance, releasing=False)


class _SecondArtifactRuntime(_ArtifactRuntime):
    async def activate(self, prepared, *, loader):
        return SimpleNamespace(activation_id="activation-2", strategy=object())


class _Credentials:
    def __init__(self, credential: dict) -> None:
        self.credential = credential

    async def resolve(self, verified, credential_scope):
        return dict(self.credential)


def _next_generation(event):
    event["payload"]["generation"] += 1
    event["aggregate_version"] += 1
    event["event_id"] = str(uuid4())


async def _no_sleep(_delay):
    return None


def _lifecycle_facts(database: Path) -> list[dict]:
    facts: list[dict] = []

    def walk(value):
        if isinstance(value, dict):
            if value.get("kind") == "RunnerDeploymentLifecycleFact.v1":
                facts.append(value)
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, str) and value.startswith("{"):
            try:
                walk(json.loads(value))
            except ValueError:
                pass

    with sqlite3.connect(database) as connection:
        for (payload,) in connection.execute(
            "SELECT payload FROM runner_fact_outbox ORDER BY source_seq_start"
        ):
            text = payload.decode("utf-8") if isinstance(payload, bytes) else payload
            walk(json.loads(text))
    return facts


def _applied_row(database: Path) -> dict:
    with sqlite3.connect(database) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT generation, observed_status, engine_handle FROM applied_deployments"
        ).fetchone()
    return dict(row)


class _Scenario:
    """Generation 1 running and supervised; generation 2 recorded and about to arrive."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        old_credential: dict | None = None,
        new_credential: dict | None = None,
        node_holder: bool = True,
        release_resolver=None,
    ) -> None:
        self.database = tmp_path / "runner-state.sqlite3"
        self.old_credential = old_credential or {"api_key": KEY_A}
        self.new_credential = new_credential or {"api_key": KEY_A}
        self.node_holder = node_holder
        self.release_resolver = release_resolver or _Resolver()
        _, self.store = _runner_fact_store(self.database)
        self.engine = _NodeEngine() if node_holder else _Engine()
        self.supervisor = EngineLifecycleSupervisor(
            engine=self.engine,
            state_store=self.store,
            artifact_capability=ArtifactRuntimeCapabilityV1.production_ready(),
            config=EngineLifecycleConfig(
                readiness_timeout_secs=1,
                restart_budget=2,
                restart_backoff_initial_secs=0.001,
                restart_backoff_max_secs=0.001,
            ),
            sleep=_no_sleep,
        )
        # What the engine looked like each time a refusal was committed.
        self.running_at_signing: list[bool] = []
        commit = self.store.commit_verified_terminal_outcome

        async def recording_commit(**kwargs):
            self.running_at_signing.append(self.engine.running)
            return await commit(**kwargs)

        self.store.commit_verified_terminal_outcome = recording_commit

    async def start_first_generation(self) -> None:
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
        _, _, self.second = _verified_command(mutate_event=_next_generation)
        await self._record(self.second, "activation-2", "e")
        self.coordinator = self._coordinator(self.second)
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

    async def record_first_generation_only(self) -> None:
        _, _, self.first = _verified_command()
        await self._record(self.first, "activation-1", "c")
        self.second = self.first
        self.coordinator = self._coordinator(self.first)

    def _coordinator(self, verified) -> RunnerCommandRuntimeCoordinator:
        return RunnerCommandRuntimeCoordinator(
            intake=_Intake(verified=verified),
            durability=self.store,
            release_resolver=self.release_resolver,
            artifact_runtime=_SecondArtifactRuntime(),
            development_artifact_runtime=None,
            entry_point_loader=object(),
            credential_resolver=_Credentials(self.new_credential),
            engine_lifecycle=self.supervisor,
            delivery_policy=POLICY,
            capability_binding=lambda verified: None,
            node_capacity=self.engine if self.node_holder else None,
        )

    async def _record(self, verified, activation_id: str, digest: str) -> None:
        await self.store.record_desired_command(
            command=verified.command,
            command_fingerprint=verified.command_fingerprint,
            verification_receipt=verified.verification_receipt,
        )
        await self.store.record_artifact_activation(
            verified=verified,
            activation_id=activation_id,
            artifact_identity_digest=digest * 64,
            artifact_authority_digest="d" * 64,
        )

    def read_answers(self, error: BaseException | None) -> None:
        async def reading(authority, runtime_spec, credential):
            if error is not None:
                raise error

        self.supervisor._require_venue_credential_restrictions = reading

    async def deliver_once(self, attempt: int):
        delivery = _Delivery(delivered_count=attempt, delivery_id=f"delivery-gen2-{attempt}")
        result = await self.coordinator.process(delivery)
        return result, delivery

    async def deliver(self, count: int = 1):
        result = None
        for attempt in range(1, count + 1):
            result, _ = await self.deliver_once(attempt)
        return result

    @property
    def supervised_generation(self) -> int | None:
        instance = self.first.command.deployment_instance_id
        task = self.coordinator._engine_supervisions.get(instance)
        if task is None or task.done():
            return None
        return self.coordinator._engine_supervision_contexts[instance][
            "verified"
        ].command.generation

    def facts_for(self, generation: int) -> list[tuple[str, str]]:
        return [
            (fact["outcome"], fact["lifecycle_state"])
            for fact in _lifecycle_facts(self.database)
            if fact["generation"] == generation
        ]

    def second_generation_facts(self) -> list[tuple[str, str]]:
        return self.facts_for(2)

    async def close(self) -> None:
        assert self.coordinator._engine_supervision_failures.empty()
        await self.coordinator.close_pending_stops()
        stop = asyncio.Event()
        stop.set()
        await self.coordinator.run_engine_supervision(stop)


def _events(logs: list[dict], name: str) -> list[dict]:
    return [entry for entry in logs if entry["event"] == name]


# --- the store and an ordinary replacement ------------------------------------


@pytest.mark.asyncio
async def test_the_store_reports_the_generation_a_replacement_replaces(tmp_path) -> None:
    scenario = _Scenario(tmp_path)
    await scenario.start_first_generation()

    state = await scenario.store.load_engine_lifecycle_state(scenario.second)

    assert state.applied_generation == 1
    assert state.applied_command_fingerprint is None
    assert state.engine_handle is None
    assert state.observed_status is None
    await scenario.close()


@pytest.mark.asyncio
async def test_a_replacement_stops_the_running_generation_before_it_starts(tmp_path) -> None:
    scenario = _Scenario(tmp_path)
    await scenario.start_first_generation()
    scenario.read_answers(None)

    result = await scenario.deliver()

    assert result.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
    assert scenario.engine.events == ["stop", "deploy"]
    assert scenario.engine.running is True
    assert scenario.supervised_generation == 2
    assert _applied_row(scenario.database)["generation"] == 2
    assert scenario.second_generation_facts() == [("applied", "running")]
    await scenario.close()


# --- refused for good: the earlier generation is stopped, then signed ----------


@pytest.mark.asyncio
async def test_a_same_key_violation_stops_the_earlier_generation_before_signing(
    tmp_path,
) -> None:
    scenario = _Scenario(tmp_path, new_credential={"api_key": KEY_A})
    await scenario.start_first_generation()
    scenario.read_answers(EngineLifecycleCredentialRejected("binance_key_withdrawals_enabled"))

    result = await scenario.deliver()

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert scenario.engine.running is False
    assert scenario.engine.events == ["stop"]
    assert scenario.running_at_signing == [False]
    assert scenario.supervised_generation is None
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    assert _applied_row(scenario.database)["observed_status"] == "quarantined"
    await scenario.close()


@pytest.mark.asyncio
async def test_a_rotated_key_violation_also_stops_the_earlier_generation_before_signing(
    tmp_path,
) -> None:
    scenario = _Scenario(tmp_path, new_credential={"api_key": KEY_B})
    await scenario.start_first_generation()
    scenario.read_answers(EngineLifecycleCredentialRejected("binance_key_withdrawals_enabled"))

    result = await scenario.deliver()

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert scenario.engine.running is False
    assert scenario.engine.events == ["stop"]
    assert scenario.running_at_signing == [False]
    assert scenario.supervised_generation is None
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    assert _applied_row(scenario.database)["observed_status"] == "quarantined"
    await scenario.close()


@pytest.mark.asyncio
async def test_a_refusal_before_apply_stops_the_earlier_generation_before_signing(
    tmp_path,
) -> None:
    scenario = _Scenario(
        tmp_path,
        release_resolver=_Resolver(StrategyReleaseResolutionRejected("release refused")),
    )
    await scenario.start_first_generation()

    result = await scenario.deliver()

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert scenario.engine.events == ["stop"]
    assert scenario.running_at_signing == [False]
    assert scenario.supervised_generation is None
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    await scenario.close()


@pytest.mark.asyncio
async def test_a_final_refusal_other_than_the_key_stops_the_earlier_generation(tmp_path) -> None:
    scenario = _Scenario(tmp_path)
    await scenario.start_first_generation()
    scenario.read_answers(EngineLifecycleRefused("live_admission_refused", "receipt_stale"))

    result = await scenario.deliver()

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert result.reason_code == "live_admission_refused:receipt_stale"
    assert scenario.engine.events == ["stop"]
    assert scenario.running_at_signing == [False]
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    await scenario.close()


@pytest.mark.asyncio
async def test_a_refused_first_start_signs_without_stopping_anything(tmp_path) -> None:
    scenario = _Scenario(tmp_path)
    await scenario.record_first_generation_only()
    scenario.read_answers(EngineLifecycleCredentialRejected("binance_key_withdrawals_enabled"))

    result, _ = await scenario.deliver_once(1)

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert scenario.engine.events == []
    assert scenario.running_at_signing == [False]
    assert scenario.facts_for(1) == [("retry_exhausted", "stopped")]
    await scenario.close()


# --- failures that may pass: running and supervised until exhaustion ------------


@pytest.mark.asyncio
async def test_a_failed_reading_keeps_the_earlier_generation_alive_and_supervised_while_retried(
    tmp_path,
) -> None:
    scenario = _Scenario(tmp_path)
    await scenario.start_first_generation()
    scenario.read_answers(EngineLifecycleCredentialUnavailable("binance_rate_limited"))

    result = await scenario.deliver()

    assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
    assert scenario.engine.running is True
    assert scenario.engine.events == []
    assert scenario.supervised_generation == 1
    assert scenario.second_generation_facts() == []
    assert _applied_row(scenario.database)["observed_status"] == "ready"
    await scenario.close()


@pytest.mark.asyncio
async def test_exhausted_readings_stop_the_earlier_generation_before_signing(tmp_path) -> None:
    scenario = _Scenario(tmp_path)
    await scenario.start_first_generation()
    scenario.read_answers(EngineLifecycleCredentialUnavailable("binance_rate_limited"))
    attempts = POLICY.max_deliver

    await scenario.deliver(attempts - 1)
    assert scenario.engine.running is True
    assert scenario.supervised_generation == 1

    result, _ = await scenario.deliver_once(attempts)

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert scenario.engine.running is False
    assert scenario.engine.events == ["stop"]
    assert scenario.running_at_signing == [False]
    assert scenario.supervised_generation is None
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    assert _applied_row(scenario.database)["observed_status"] == "quarantined"
    await scenario.close()


@pytest.mark.asyncio
async def test_an_exhausted_lifecycle_block_stops_the_earlier_generation_before_signing(
    tmp_path,
) -> None:
    scenario = _Scenario(tmp_path)
    await scenario.start_first_generation()
    scenario.read_answers(None)
    authorized = scenario.supervisor._require_authorized_runtime

    def refuse_the_new_generation(verified, runtime_spec, credential):
        if verified.command.generation == 2:
            raise EngineLifecycleBlocked(
                "live execution is disabled until the immutable runtime receipt is accepted"
            )
        return authorized(verified, runtime_spec, credential)

    scenario.supervisor._require_authorized_runtime = refuse_the_new_generation

    for attempt in range(1, POLICY.max_deliver):
        result, _ = await scenario.deliver_once(attempt)
        assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
        assert scenario.engine.running is True
        assert scenario.supervised_generation == 1
    result, _ = await scenario.deliver_once(POLICY.max_deliver)

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert scenario.engine.events == ["stop"]
    assert scenario.running_at_signing == [False]
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    await scenario.close()


@pytest.mark.asyncio
async def test_the_unsupervised_crash_window_while_readings_are_retried_is_bounded(
    tmp_path,
) -> None:
    # While the new generation's reading is retried, the earlier generation is
    # supervised, but its supervision reads the new desired command and so does
    # not restart a crash (accepted until the earlier generation is kept as its
    # own command). The window lasts five deliveries, with 10 + 30 + 60 + 120 =
    # 220 seconds of back-off between them. That is not a wall-clock bound: each
    # delivery's own processing (a reading takes up to 30 seconds) comes on top,
    # and it does not cover a command kept for its capability binding, which waits
    # for a restart.
    scenario = _Scenario(tmp_path)
    await scenario.start_first_generation()
    scenario.read_answers(EngineLifecycleCredentialUnavailable("binance_rate_limited"))
    delays = []

    result, delivery = await scenario.deliver_once(1)
    delays.append(delivery.events)
    scenario.engine.crash(
        scenario.supervisor._require_authorized_runtime(
            scenario.first, scenario.spec, scenario.old_credential
        )
    )
    await asyncio.sleep(0.05)
    assert scenario.supervised_generation is None, "the crash is not handled"
    assert scenario.engine.events == []
    assert scenario.facts_for(1) == [("applied", "running")]
    for attempt in range(2, POLICY.max_deliver):
        result, delivery = await scenario.deliver_once(attempt)
        delays.append(delivery.events)
    result, _ = await scenario.deliver_once(POLICY.max_deliver)

    # Heartbeats may renew a delivery while it is processed; each ends with its retry.
    assert [[event for event in events if event != "in_progress"] for events in delays] == [
        ["nak:10.0"],
        ["nak:30.0"],
        ["nak:60.0"],
        ["nak:120.0"],
    ]
    assert sum(POLICY.backoff_for(n) for n in range(1, POLICY.max_deliver)) == 220.0
    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    # Nothing ran any more, so nothing was stopped before the refusal was signed.
    assert scenario.engine.events == []
    assert scenario.running_at_signing == [False]
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    await scenario.close()


# --- a stop that fails is never signed over -----------------------------------


@pytest.mark.asyncio
async def test_a_failed_stop_is_not_signed_keeps_supervising_and_is_retried_next_delivery(
    tmp_path,
) -> None:
    scenario = _Scenario(tmp_path)
    await scenario.start_first_generation()
    scenario.read_answers(EngineLifecycleCredentialRejected("binance_key_withdrawals_enabled"))
    scenario.engine.failing_stops = 1

    with capture_logs() as logs:
        first, delivery = await scenario.deliver_once(1)

    assert first.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
    # Heartbeats may renew the delivery while it is processed; what it ends with is the retry.
    assert [event for event in delivery.events if event != "in_progress"] == ["nak:10.0"]
    assert scenario.engine.running is True
    assert scenario.supervised_generation == 1
    assert scenario.second_generation_facts() == []
    (failed,) = _events(logs, "replaced_generation_stop_failed")
    assert failed["log_level"] == "error"
    assert failed["error_type"] == "RuntimeError"
    assert failed["delivered_count"] == 1
    assert _events(logs, "replaced_generation_stop_stuck") == []

    second, _ = await scenario.deliver_once(2)

    assert second.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert scenario.engine.events == ["stop", "stop"]
    assert scenario.running_at_signing == [False]
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    await scenario.close()


@pytest.mark.asyncio
async def test_a_stop_failing_below_the_boundary_is_retried_and_never_signed(tmp_path) -> None:
    # From the boundary on the delivery is acknowledged and the stop continues in the
    # background (test_runner_refusal_pending_stop); below it every delivery is retried.
    scenario = _Scenario(tmp_path)
    await scenario.start_first_generation()
    scenario.read_answers(EngineLifecycleCredentialRejected("binance_key_withdrawals_enabled"))
    scenario.engine.failing_stops = 1_000
    deliveries = POLICY.max_deliver - 1

    with capture_logs() as logs:
        for attempt in range(1, deliveries + 1):
            result, delivery = await scenario.deliver_once(attempt)
            assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
            assert delivery.events[-1] == f"nak:{POLICY.backoff_for(attempt)}"
            assert scenario.engine.running is True
            assert scenario.supervised_generation == 1

    failed = _events(logs, "replaced_generation_stop_failed")
    assert [entry["delivered_count"] for entry in failed] == list(range(1, deliveries + 1))
    assert all(entry["log_level"] == "error" for entry in failed)
    assert failed[-1]["generation"] == 2
    assert failed[-1]["error_type"] == "RuntimeError"
    assert _events(logs, "replaced_generation_stop_stuck") == []
    assert scenario.running_at_signing == []
    assert scenario.second_generation_facts() == []
    await scenario.close()


@pytest.mark.asyncio
async def test_a_stop_that_returns_while_the_node_still_runs_is_not_signed(tmp_path) -> None:
    scenario = _Scenario(tmp_path)
    await scenario.start_first_generation()
    scenario.read_answers(EngineLifecycleCredentialRejected("binance_key_withdrawals_enabled"))
    scenario.engine.stop_leaves_node = True

    with capture_logs() as logs:
        result, _ = await scenario.deliver_once(1)

    assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
    assert scenario.engine.events == ["stop"]
    assert scenario.engine.running is True
    assert scenario.supervised_generation == 1
    assert scenario.second_generation_facts() == []
    (failed,) = _events(logs, "replaced_generation_stop_failed")
    assert failed["error_type"] == "node_still_held"
    await scenario.close()


@pytest.mark.asyncio
async def test_without_a_node_holder_a_returned_stop_is_taken_as_stopped(tmp_path) -> None:
    scenario = _Scenario(tmp_path, node_holder=False)
    await scenario.start_first_generation()
    scenario.read_answers(EngineLifecycleCredentialRejected("binance_key_withdrawals_enabled"))

    result = await scenario.deliver()

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert scenario.engine.events == ["stop"]
    assert scenario.running_at_signing == [False]
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    await scenario.close()
