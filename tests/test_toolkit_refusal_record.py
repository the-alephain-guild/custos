"""A refusal before activation leaves the same durable record as a refusal by the engine.

Consumers read the quarantine from the runner state store and the lifecycle fact
it enqueues. Moving the toolkit refusal ahead of activation must not change that
shape: the same outcome, reason, desired and applied state and the same signed
lifecycle fact, through the real state store.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from custos.core.engine_lifecycle import EngineLifecycleQuarantined
from custos.core.engine_protocol import EngineDeploymentRefused
from custos.core.runner_command_intake import CommandDeliveryPolicy
from custos.core.runner_command_runtime import RunnerCommandRuntimeCoordinator
from tests.test_engine_recovery_persistence import Engine, supervisor
from tests.test_runner_fact_store import _runner_fact_store, _verified_command

REASON = "runtime_engine_differs_from_build"
_CLOCK_FIELDS = frozenset({"occurred_at", "observed_at"})


class _RefusingEngine(Engine):
    """Refuses as the host does on live: a final EngineDeploymentRefused."""

    async def deploy(self, spec, credential, artifact):
        self.deploy_calls += 1
        raise EngineDeploymentRefused(REASON, "live runs a strategy only on its build toolkit")


async def _store(path: Path, *, activated: bool):
    outbox, store = _runner_fact_store(path)
    _, _, verified = _verified_command()
    await store.record_desired_command(
        command=verified.command,
        command_fingerprint=verified.command_fingerprint,
        verification_receipt=verified.verification_receipt,
    )
    if activated:
        await store.record_artifact_activation(
            verified=verified,
            activation_id="activation-1",
            artifact_identity_digest="c" * 64,
            artifact_authority_digest="d" * 64,
        )
    return outbox, store, verified


async def _record(path: Path, outbox, store, verified) -> dict:
    state = await store.load_engine_lifecycle_state(verified)
    facts = []
    for batch in await outbox.pending():
        document = json.loads(batch.payload)
        for fact in document["facts"]:
            # Only the clock differs between two runs; the event id is deterministic.
            facts.append({key: value for key, value in fact.items() if key not in _CLOCK_FIELDS})
    with sqlite3.connect(path) as connection:
        outcomes = connection.execute(
            "SELECT outcome, reason_code, durable_disposition FROM command_outcomes"
        ).fetchall()
    return {
        "desired_status": state.desired_status,
        "observed_status": state.observed_status,
        "quarantine_reason": state.quarantine_reason,
        "restart_count": state.restart_count,
        "outcomes": outcomes,
        "facts": facts,
    }


@pytest.mark.asyncio
async def test_a_refusal_before_activation_records_what_an_engine_refusal_records(
    tmp_path: Path,
) -> None:
    # The engine refuses inside the lifecycle, after activation.
    engine_db = tmp_path / "engine-refusal.sqlite"
    outbox, store, verified = await _store(engine_db, activated=True)
    with pytest.raises(EngineLifecycleQuarantined, match=REASON):
        await supervisor(store, _RefusingEngine("host")).apply(
            delivery_id="delivery-1",
            verified=verified,
            runtime_spec={"trading_mode": "sandbox", "connector": "binance"},
            credential={},
            artifact=SimpleNamespace(activation_id="activation-1", strategy=object()),
            artifact_policy_id="policy-1",
        )
    by_engine = await _record(engine_db, outbox, store, verified)

    # The command runtime refuses before anything is activated.
    early_db = tmp_path / "before-activation.sqlite"
    outbox, store, verified = await _store(early_db, activated=False)
    with pytest.raises(EngineLifecycleQuarantined, match=REASON):
        await supervisor(store, Engine("unused")).refuse_before_activation(
            delivery_id="delivery-1", verified=verified, reason_code=REASON
        )
    before_activation = await _record(early_db, outbox, store, verified)

    assert by_engine["outcomes"] == [("retry_exhausted", REASON, "term")]
    assert by_engine["desired_status"] == "quarantined"
    assert by_engine["quarantine_reason"] == REASON
    assert [fact["kind"] for fact in by_engine["facts"]] == ["RunnerDeploymentLifecycleFact.v1"]
    assert before_activation == by_engine


class _SupervisedEngine(Engine):
    """A running node whose terminal wait ends when it is stopped, as a real one does."""

    def __init__(self, name):
        super().__init__(name)
        self.stopped = asyncio.Event()
        self.watcher: asyncio.Task | None = None
        self.watched_at_stop: list[bool] = []

    async def stop(self, instance):
        # Was the previous generation still being supervised when the node stopped?
        self.watched_at_stop.append(self.watcher is not None and not self.watcher.done())
        await super().stop(instance)
        self.stopped.set()

    async def wait_terminal(self, authority):
        await self.stopped.wait()
        return await super().wait_terminal(authority)


@pytest.mark.asyncio
async def test_a_refusal_before_activation_ends_the_running_supervision_before_stopping(
    tmp_path: Path,
) -> None:
    """The order the other refusal paths keep: unsupervise first, then touch the engine."""

    outbox, store, verified = await _store(tmp_path / "supervised.sqlite", activated=True)
    engine = _SupervisedEngine("running")
    lifecycle = supervisor(store, engine)
    context = dict(
        delivery_id="delivery-1",
        verified=verified,
        runtime_spec={"trading_mode": "sandbox", "connector": "binance"},
        credential={},
        artifact=SimpleNamespace(activation_id="activation-1", strategy=object()),
        artifact_policy_id="policy-1",
    )
    await lifecycle.apply(**context)
    coordinator = RunnerCommandRuntimeCoordinator(
        intake=None,
        durability=store,
        release_resolver=None,
        artifact_runtime=None,
        entry_point_loader=None,
        credential_resolver=None,
        engine_lifecycle=lifecycle,
        delivery_policy=CommandDeliveryPolicy(),
        capability_binding=lambda verified: None,
    )
    coordinator._start_engine_supervision(**context)  # noqa: SLF001
    engine.watcher = coordinator._engine_supervisions[  # noqa: SLF001
        verified.command.deployment_instance_id
    ]
    await asyncio.sleep(0)

    with pytest.raises(EngineLifecycleQuarantined, match=REASON):
        await coordinator._refuse_before_activation("delivery-2", verified, REASON)  # noqa: SLF001

    assert engine.watched_at_stop == [False]
    assert engine.watcher.cancelled()
    assert engine.deploy_calls == 1
    state = await store.load_engine_lifecycle_state(verified)
    assert (state.desired_status, state.quarantine_reason) == ("quarantined", REASON)


async def _applied(path: Path):
    """A deployment this process applied and saw ready, as a recovery finds it."""

    outbox, store, verified = await _store(path, activated=True)
    await supervisor(store, Engine("previous")).apply(
        delivery_id="delivery-1",
        verified=verified,
        runtime_spec={"trading_mode": "sandbox", "connector": "binance"},
        credential={},
        artifact=SimpleNamespace(activation_id="activation-1", strategy=object()),
        artifact_policy_id="policy-1",
    )
    return outbox, store, verified


async def _outcomes(path: Path) -> list[tuple]:
    with sqlite3.connect(path) as connection:
        return connection.execute(
            "SELECT outcome, reason_code, durable_disposition FROM command_outcomes"
            " ORDER BY outcome"
        ).fetchall()


@pytest.mark.parametrize("activation", ["kept-active", "quarantined"])
@pytest.mark.asyncio
async def test_a_recovery_refused_before_activation_is_quarantined_whatever_its_activation(
    tmp_path: Path, activation: str
) -> None:
    """After a restart the earlier activation may still be active, or already quarantined."""

    path = tmp_path / f"recovery-{activation}.sqlite"
    _outbox, store, verified = await _applied(path)
    if activation == "quarantined":
        await store.quarantine_artifact_activation(
            command=verified.command, activation_id="activation-1", reason="test"
        )
    before = await store.load_engine_lifecycle_state(verified)

    with pytest.raises(EngineLifecycleQuarantined, match=REASON):
        await supervisor(store, Engine("restarted")).refuse_before_activation(
            delivery_id="startup-recovery", verified=verified, reason_code=REASON
        )

    after = await store.load_engine_lifecycle_state(verified)
    assert (after.desired_status, after.quarantine_reason) == ("quarantined", REASON)
    assert after.restart_count == before.restart_count
    assert ("retry_exhausted", REASON, "term") in await _outcomes(path)


@pytest.mark.asyncio
async def test_a_second_refusal_keeps_the_first_quarantine(tmp_path: Path) -> None:
    path = tmp_path / "twice.sqlite"
    _outbox, store, verified = await _store(path, activated=False)
    lifecycle = supervisor(store, Engine("unused"))
    with pytest.raises(EngineLifecycleQuarantined, match=REASON):
        await lifecycle.refuse_before_activation(
            delivery_id="delivery-1", verified=verified, reason_code=REASON
        )

    with pytest.raises(EngineLifecycleQuarantined, match=REASON):
        await lifecycle.refuse_before_activation(
            delivery_id="delivery-1-redelivered",
            verified=verified,
            reason_code="runtime_toolkit_differs_from_build",
        )

    assert await _outcomes(path) == [("retry_exhausted", REASON, "term")]


class _RefusesTheNextGeneration(Engine):
    """Deploys generation 1, then refuses the next deployment as the host does on live."""

    async def deploy(self, spec, credential, artifact):
        if self.deploy_calls:
            self.deploy_calls += 1
            raise EngineDeploymentRefused(REASON, "live runs a strategy only on its build toolkit")
        return await super().deploy(spec, credential, artifact)


async def _generation_two_refused(path: Path, *, before_activation: bool) -> dict:
    from tests.test_runner_command_runtime_failure_modes import _lifecycle_command

    outbox, store, first = await _store(path, activated=True)
    engine = _RefusesTheNextGeneration("generation-1")
    lifecycle = supervisor(store, engine)
    spec = {"trading_mode": "sandbox", "connector": "binance"}
    await lifecycle.apply(
        delivery_id="delivery-1",
        verified=first,
        runtime_spec=spec,
        credential={},
        artifact=SimpleNamespace(activation_id="activation-1", strategy=object()),
        artifact_policy_id="policy-1",
    )
    second = _lifecycle_command("running", 2)
    await store.record_desired_command(
        command=second.command,
        command_fingerprint=second.command_fingerprint,
        verification_receipt=second.verification_receipt,
    )
    with pytest.raises(EngineLifecycleQuarantined, match=REASON):
        if before_activation:
            await lifecycle.refuse_before_activation(
                delivery_id="delivery-2", verified=second, reason_code=REASON
            )
        else:
            await store.record_artifact_activation(
                verified=second,
                activation_id="activation-2",
                artifact_identity_digest="e" * 64,
                artifact_authority_digest="f" * 64,
            )
            await lifecycle.apply(
                delivery_id="delivery-2",
                verified=second,
                runtime_spec=spec,
                credential={},
                artifact=SimpleNamespace(activation_id="activation-2", strategy=object()),
                artifact_policy_id="policy-2",
            )
    record = await _record(path, outbox, store, second)
    # The applied deployment is generation 1's: the store answers it only to the
    # identity it was applied under, so it is read with generation 1.
    applied = await store.load_engine_lifecycle_state(first)
    record["applied"] = {
        "applied_generation": applied.applied_generation,
        "applied_command_fingerprint": applied.applied_command_fingerprint,
        "engine_handle": applied.engine_handle,
        "observed_status": applied.observed_status,
        "quarantine_reason": applied.quarantine_reason,
        "restart_count": applied.restart_count,
    }
    return record


@pytest.mark.asyncio
async def test_after_an_applied_generation_both_refusals_record_the_same(tmp_path: Path) -> None:
    by_engine = await _generation_two_refused(tmp_path / "engine.sqlite", before_activation=False)
    before_activation = await _generation_two_refused(
        tmp_path / "before-activation.sqlite", before_activation=True
    )

    assert ("retry_exhausted", REASON, "term") in by_engine["outcomes"]
    assert sorted(outcome for outcome, _reason, _disposition in by_engine["outcomes"]) == [
        "applied",
        "retry_exhausted",
    ]
    assert by_engine["desired_status"] == "quarantined"
    assert by_engine["quarantine_reason"] == REASON
    # Generation 1's applied record is there, and the refusal marked it quarantined.
    assert by_engine["applied"]["applied_generation"] == 1
    assert by_engine["applied"]["engine_handle"] is not None
    assert by_engine["applied"]["observed_status"] == "quarantined"
    assert by_engine["applied"]["quarantine_reason"] == REASON
    assert before_activation == by_engine
