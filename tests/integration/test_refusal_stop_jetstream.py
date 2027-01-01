"""Exercise pending stop recovery with a real, single-slot JetStream durable.

The broker, signed sandbox command, coordinator and SQLite state are real. The
engine is the lifecycle test double. Restart means a fresh coordinator and
connection over the same database, without retaining the previous worker.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from unittest.mock import patch
from uuid import uuid4

import nats
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from nats.errors import ConnectionClosedError
from nats.js.api import AckPolicy, ConsumerConfig

from custos.cli._daemon import _start_command_intake
from custos.core.runner_command_intake import CommandIntakeCoordinator
from custos.core.runner_command_runtime import RunnerCommandRuntimeStatus
from custos.core.runner_control_consumer import JetStreamCommandDelivery, RunnerControlConsumerV1
from custos.core.runner_fact import RunnerFactContractError
from tests.integration.test_runner_fact_publication import _run, _wait_ready
from tests.test_runner_fact_store import _command_authenticator, _verified_command
from tests.test_runner_policy_runtime import _policy_authenticator
from tests.test_runner_refusal_pending_stop import _conflicting, _PendingScenario
from tests.test_runner_replacement_failure_modes import POLICY, _applied_row, _lifecycle_facts

_STREAM = "REFUSAL_TEST"
_DURABLE = "refusal_stop"
# Accelerate only the test clocks. The server can redeliver beyond the local bound.
_POLICY = replace(POLICY, ack_wait_seconds=1.0, backoff_seconds=(0.15,))


def _real_intake(scenario):
    scenario.coordinator._policy = _POLICY
    scenario.use_intake(
        CommandIntakeCoordinator(
            authenticator=_command_authenticator(), durability=scenario.store, policy=_POLICY
        )
    )


async def _bind(js):
    info = await js.consumer_info(_STREAM, _DURABLE)
    assert info.config.max_ack_pending == 1
    assert info.config.ack_policy == AckPolicy.EXPLICIT
    assert info.config.ack_wait == _POLICY.ack_wait_seconds
    return await js.subscribe_bind(
        stream=_STREAM, config=info.config, consumer=_DURABLE, manual_ack=True
    )


def _outcomes(scenario, conflict):
    return [
        (fact["outcome"], fact["lifecycle_state"])
        for fact in _lifecycle_facts(scenario.database)
        if fact["command_fingerprint"] == conflict.command_fingerprint
    ]


async def _lose_ack(connection, scenario, raw, subject, conflict):
    js = connection.jetstream()
    await js.add_stream(name=_STREAM, subjects=[subject])
    await js.add_consumer(
        _STREAM,
        config=ConsumerConfig(
            durable_name=_DURABLE,
            deliver_subject="refusal.test.delivery",
            filter_subject=subject,
            ack_policy=AckPolicy.EXPLICIT,
            ack_wait=_POLICY.ack_wait_seconds,
            max_ack_pending=1,
            max_deliver=-1,
        ),
    )
    sub = await _bind(js)
    await connection.flush()
    published = await js.publish(subject, raw)
    assert published.seq == 1
    # No progress or acknowledgement on delivery one. The next delivery is
    # the positive control proving that this server really expires the lease.
    original = JetStreamCommandDelivery(await sub.next_msg(timeout=5))
    assert original.delivered_count == 1
    assert original.delivery_id == f"{_STREAM}:{_DURABLE}:1"

    scenario.hold_background()
    scenario.engine.failing_stops = _POLICY.max_deliver
    plain_stop = scenario.engine.stop
    stop_attempts = 0
    lease_observations = []

    async def stopping(instance):
        nonlocal stop_attempts
        stop_attempts += 1
        if stop_attempts == 1:
            # The first *processed* delivery must survive two ACK deadlines.
            await asyncio.sleep(2.25 * _POLICY.ack_wait_seconds)
            state = await js.consumer_info(_STREAM, _DURABLE)
            lease_observations.append((state.delivered.consumer_seq, state.num_ack_pending))
        if stop_attempts == _POLICY.max_deliver - 1:
            # Break the transport before process() acknowledges the durable row.
            await connection.close()
        await plain_stop(instance)

    scenario.engine.stop = stopping
    for count in range(2, _POLICY.max_deliver + 1):
        delivery = JetStreamCommandDelivery(await sub.next_msg(timeout=5))
        assert delivery.delivery_id == original.delivery_id
        assert delivery.delivered_count == count
        assert delivery.data == raw
        if count == _POLICY.max_deliver:
            with pytest.raises(ConnectionClosedError):
                await scenario.coordinator.process(delivery)
        else:
            result = await scenario.coordinator.process(delivery)
            assert result.status is RunnerCommandRuntimeStatus.RETRY_SCHEDULED
            assert result.intake.verified.command_fingerprint == conflict.command_fingerprint
            assert await scenario.pending() is None

    assert lease_observations == [(2, 1)]
    assert stop_attempts == _POLICY.max_deliver - 1
    assert scenario.engine.running
    assert scenario.running_at_signing == []
    assert _outcomes(scenario, conflict) == []
    pending = await scenario.pending()
    assert pending.delivery_id == original.delivery_id
    assert pending.attempts == _POLICY.max_deliver
    assert pending.verified.command_fingerprint == conflict.command_fingerprint
    assert pending.outcome == "conflict" and pending.stage == "stop"
    assert scenario.coordinator.pending_stop_in_progress(scenario.instance)
    return pending


async def _resume(connection, scenario, conflict, pending):
    js = connection.jetstream()
    before = await js.consumer_info(_STREAM, _DURABLE)
    assert before.num_ack_pending == 1
    assert before.ack_floor.stream_seq == 0
    scenario.hold_background()
    commit = scenario.store.commit_verified_terminal_outcome
    attempts = []

    async def unavailable(**kwargs):
        attempts.append(kwargs["delivery_id"])
        raise RunnerFactContractError("instance is not bound by the runner capability")

    scenario.store.commit_verified_terminal_outcome = unavailable
    workers = []

    class LocalClient:
        trading_mode = "sandbox"

        async def subscribe_control(self):
            workers.append(scenario.pending_task())
            return await _bind(js)

    results = []
    process = scenario.coordinator.process

    async def observed(delivery):
        # The durable's floor also moves on TERM. Observe the actual nats-py
        # calls while forwarding each one to the broker unmodified.
        message = delivery.message
        with (
            patch.object(message, "ack", wraps=message.ack) as ack,
            patch.object(message, "term", wraps=message.term) as term,
            patch.object(message, "nak", wraps=message.nak) as nak,
        ):
            result = await process(delivery)
        ack.assert_awaited_once_with()
        term.assert_not_called()
        nak.assert_not_called()
        results.append((delivery.delivery_id, delivery.delivered_count, result.status))
        return result

    scenario.coordinator.process = observed
    consumer = RunnerControlConsumerV1(
        command_runtime=scenario.coordinator,
        state_store=scenario.store,
        policy_authenticator=_policy_authenticator(Ed25519PrivateKey.generate()),
    )
    stop = asyncio.Event()
    tasks = await _start_command_intake(
        state_store=scenario.store,
        command_runtime=scenario.coordinator,
        capability=None,
        control_consumer=consumer,
        clients={"sandbox": LocalClient()},
        enabled_modes=("sandbox",),
        stop=stop,
    )
    try:
        await scenario.until(lambda: bool(results) or tasks[0].done(), timeout=6)
        if tasks[0].done():
            await tasks[0]
            pytest.fail("consumer ended before acknowledging the pending refusal")
        assert results == [
            (
                pending.delivery_id,
                _POLICY.max_deliver + 1,
                RunnerCommandRuntimeStatus.DEFERRED_AWAITING_REFUSAL_STOP,
            )
        ]
        assert workers == [scenario.pending_task()] and workers[0] is not None
        assert not workers[0].done()
        assert attempts == [pending.delivery_id]
        assert not scenario.engine.events
        await connection.flush()
        async with asyncio.timeout(3):
            while True:
                confirmed = await js.consumer_info(_STREAM, _DURABLE)
                if confirmed.ack_floor.stream_seq == 1 and confirmed.num_ack_pending == 0:
                    break
                await asyncio.sleep(0.02)
        assert confirmed.delivered.consumer_seq == _POLICY.max_deliver + 1
        assert confirmed.ack_floor.stream_seq == 1
        assert confirmed.num_ack_pending == confirmed.num_pending == 0
        assert (await scenario.pending()).delivery_id == pending.delivery_id
        assert _outcomes(scenario, conflict) == []
        scenario.store.commit_verified_terminal_outcome = commit
        await scenario.run_background_attempts(1)
        assert await scenario.pending() is None
        assert _outcomes(scenario, conflict) == [("conflict", "stopped")]
        assert scenario.running_at_signing == [False]
        assert _applied_row(scenario.database)["observed_status"] == "quarantined"
        assert await scenario.store.list_recoverable_desired_command_identities() == ()
        assert not scenario.engine.events
    finally:
        stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _exercise(url, tmp_path):
    raw, subject, conflict = _verified_command(mutate_event=_conflicting)
    previous = _PendingScenario(tmp_path)
    connection = await nats.connect(url, allow_reconnect=False)
    try:
        await previous.start_first_generation_without_successor()
        _real_intake(previous)
        pending = await _lose_ack(connection, previous, raw, subject, conflict)
    finally:
        await connection.close()
        await previous.close()
    restarted = _PendingScenario(tmp_path)
    restarted.first = previous.first
    restarted.coordinator = restarted._coordinator(conflict)
    _real_intake(restarted)
    connection = await nats.connect(url, allow_reconnect=False)
    try:
        await _resume(connection, restarted, conflict, pending)
    finally:
        await connection.close()
        await restarted.close()


@pytest.mark.integration
@pytest.mark.docker
def test_conflict_lease_ack_loss_and_redelivery_across_restart(tmp_path):
    if os.environ.get("CUSTOS_RUN_REAL_REFUSAL_STOP") != "1":
        pytest.skip("set CUSTOS_RUN_REAL_REFUSAL_STOP=1 to exercise JetStream")
    name = f"custos-refusal-{uuid4().hex}"
    _run(
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "-d",
        "--name",
        name,
        "-p",
        "127.0.0.1::4222",
        "nats:2.10-alpine",
        "-js",
    )
    try:
        _wait_ready(name)
        mapping = _run("docker", "port", name, "4222/tcp").stdout.strip()
        host, port = mapping.rsplit(":", 1)
        assert host == "127.0.0.1"
        asyncio.run(_exercise(f"nats://127.0.0.1:{int(port)}", tmp_path))
    finally:
        _run("docker", "stop", "-t", "1", name, check=False)
