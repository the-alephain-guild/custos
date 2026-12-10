"""A refused replacement generation must leave the instance as it says it does.

Real RunnerStateStore (sqlite), real EngineLifecycleSupervisor and real
RunnerCommandRuntimeCoordinator, driven through ``process()``. The engine stands
in for NtTradingNodeHost: one node per instance, a second deploy is refused while
it runs. The golden command is sandbox, where the lifecycle takes no venue
reading, so the reading is replaced on the supervisor with one that answers as a
live reading would; everything around it is the production path.

Each case asserts that the engine's actual state, the supervision of the earlier
generation and the signed lifecycle fact agree.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from custos.artifacts.runtime import ArtifactRuntimeCapabilityV1
from custos.core.engine_lifecycle import (
    EngineLifecycleConfig,
    EngineLifecycleCredentialRejected,
    EngineLifecycleCredentialUnavailable,
    EngineLifecycleSupervisor,
)
from custos.core.engine_protocol import EngineReadinessChecks, EngineReadyReceipt
from custos.core.runner_command_intake import CommandDeliveryPolicy
from custos.core.runner_command_runtime import (
    RunnerCommandRuntimeCoordinator,
    RunnerCommandRuntimeStatus,
)
from tests.test_runner_command_runtime import _ArtifactRuntime, _Delivery, _Intake, _Resolver
from tests.test_runner_fact_store import _runner_fact_store, _verified_command

KEY_A = "fake-replacement-api-key-aaaaaaaa"
KEY_B = "fake-replacement-api-key-bbbbbbbb"


class _Engine:
    """One node per instance; a second deploy is refused while it runs."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.running = False
        self.terminal = asyncio.Event()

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
        return "handle"

    async def stop(self, instance):
        self.events.append("stop")
        self.running = False

    async def wait_ready(self, authority, *, timeout_secs):
        if not self.running:
            raise RuntimeError("no process-local engine")
        return EngineReadyReceipt.from_authority(
            authority, checks=EngineReadinessChecks.all_ready(), ready_at_ns=1
        )

    async def wait_terminal(self, authority):
        await self.terminal.wait()
        raise AssertionError("the test engine never ends on its own")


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

    def __init__(self, tmp_path: Path, *, old_credential: dict, new_credential: dict) -> None:
        self.database = tmp_path / "runner-state.sqlite3"
        self.old_credential = old_credential
        self.new_credential = new_credential
        _, self.store = _runner_fact_store(self.database)
        self.engine = _Engine()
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
        self.coordinator = RunnerCommandRuntimeCoordinator(
            intake=_Intake(verified=self.second),
            durability=self.store,
            release_resolver=_Resolver(),
            artifact_runtime=_SecondArtifactRuntime(),
            development_artifact_runtime=None,
            entry_point_loader=object(),
            credential_resolver=_Credentials(self.new_credential),
            engine_lifecycle=self.supervisor,
            delivery_policy=CommandDeliveryPolicy(in_progress_interval_seconds=0.01),
            capability_binding=lambda verified: None,
        )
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

    async def deliver(self, count: int = 1):
        result = None
        for attempt in range(1, count + 1):
            result = await self.coordinator.process(
                _Delivery(delivered_count=attempt, delivery_id=f"delivery-gen2-{attempt}")
            )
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

    def second_generation_facts(self) -> list[tuple[str, str]]:
        return [
            (fact["outcome"], fact["lifecycle_state"])
            for fact in _lifecycle_facts(self.database)
            if fact["generation"] == 2
        ]

    async def close(self) -> None:
        stop = asyncio.Event()
        stop.set()
        await self.coordinator.run_engine_supervision(stop)


@pytest.mark.asyncio
async def test_the_store_reports_the_generation_a_replacement_replaces(tmp_path) -> None:
    scenario = _Scenario(tmp_path, old_credential={}, new_credential={})
    await scenario.start_first_generation()

    state = await scenario.store.load_engine_lifecycle_state(scenario.second)

    assert state.applied_generation == 1
    assert state.applied_command_fingerprint is None
    assert state.engine_handle is None
    assert state.observed_status is None
    await scenario.close()


@pytest.mark.asyncio
async def test_a_replacement_stops_the_running_generation_before_it_starts(tmp_path) -> None:
    scenario = _Scenario(tmp_path, old_credential={}, new_credential={})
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


@pytest.mark.asyncio
async def test_a_same_key_violation_stops_the_earlier_generation_before_signing(
    tmp_path,
) -> None:
    scenario = _Scenario(
        tmp_path, old_credential={"api_key": KEY_A}, new_credential={"api_key": KEY_A}
    )
    await scenario.start_first_generation()
    scenario.read_answers(EngineLifecycleCredentialRejected("binance_key_withdrawals_enabled"))

    result = await scenario.deliver()

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert scenario.engine.running is False
    assert scenario.engine.events == ["stop"]
    assert scenario.supervised_generation is None
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    assert _applied_row(scenario.database)["observed_status"] == "quarantined"
    await scenario.close()


@pytest.mark.asyncio
async def test_an_unknown_earlier_key_is_treated_as_the_same_key(tmp_path) -> None:
    scenario = _Scenario(tmp_path, old_credential={}, new_credential={"api_key": KEY_B})
    await scenario.start_first_generation()
    scenario.read_answers(EngineLifecycleCredentialRejected("binance_key_withdrawals_enabled"))

    await scenario.deliver()

    assert scenario.engine.running is False
    assert scenario.supervised_generation is None
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    await scenario.close()


@pytest.mark.asyncio
async def test_a_rotated_key_violation_leaves_the_earlier_generation_running_and_supervised(
    tmp_path,
) -> None:
    scenario = _Scenario(
        tmp_path, old_credential={"api_key": KEY_A}, new_credential={"api_key": KEY_B}
    )
    await scenario.start_first_generation()
    scenario.read_answers(EngineLifecycleCredentialRejected("binance_key_withdrawals_enabled"))

    result = await scenario.deliver()

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert scenario.engine.running is True
    assert scenario.engine.events == []
    assert scenario.supervised_generation == 1
    assert scenario.second_generation_facts() == [("retry_exhausted", "running")]
    applied = _applied_row(scenario.database)
    assert (applied["generation"], applied["observed_status"]) == (1, "ready")
    await scenario.close()


@pytest.mark.asyncio
async def test_a_failed_reading_leaves_the_earlier_generation_running_and_supervised(
    tmp_path,
) -> None:
    scenario = _Scenario(
        tmp_path, old_credential={"api_key": KEY_A}, new_credential={"api_key": KEY_A}
    )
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
    scenario = _Scenario(
        tmp_path, old_credential={"api_key": KEY_A}, new_credential={"api_key": KEY_A}
    )
    await scenario.start_first_generation()
    scenario.read_answers(EngineLifecycleCredentialUnavailable("binance_rate_limited"))
    attempts = scenario.coordinator._policy.max_deliver

    await scenario.deliver(attempts - 1)
    assert scenario.engine.running is True
    assert scenario.supervised_generation == 1

    result = await scenario.coordinator.process(
        _Delivery(delivered_count=attempts, delivery_id="delivery-gen2-last")
    )

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert scenario.engine.running is False
    assert scenario.engine.events == ["stop"]
    assert scenario.supervised_generation is None
    assert scenario.second_generation_facts() == [("retry_exhausted", "stopped")]
    assert _applied_row(scenario.database)["observed_status"] == "quarantined"
    await scenario.close()
