"""Command outages travel in the signed outbox even if heartbeats keep coming."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from custos.core import runner_control_consumer as control
from custos.core.command_channel_report import CommandChannelReporter
from custos.core.nats_client import ControlBacklog, CrucibleNatsClient
from custos.core.runtime_log_fact import RunnerRuntimeLogEmitter, RuntimeLogRedactor
from tests.test_runner_policy_reports import FIRST, SECOND, TESTNET, Runner

LIVE = replace(FIRST, trading_mode="live")
OTHER = replace(SECOND, trading_mode="live")
LOST = "runner_commands_unheard"
BACK = "runner_commands_heard_again"
REPLACED = "runner_control_consumer_replaced"


def _client(authority):
    identity = dict(
        tenant_id=authority.tenant_id, runner_id=authority.runner_id, assert_active=lambda: None
    )
    return CrucibleNatsClient(
        connection_profile=SimpleNamespace(**identity, trading_mode=authority.trading_mode),
        tenant_id=authority.tenant_id,
        runner_id=str(authority.runner_id),
        machine_credential=SimpleNamespace(**identity),
    )


def _late(seconds=240):
    return control._Hearing(
        heard_all=control._Moment(
            clock=time.monotonic() - seconds,
            at=datetime.now(UTC) - timedelta(seconds=seconds),
        ),
        reason="diagnostic stays local",
    )


def _catch_up(hearing):
    hearing.left_at(control._Moment(), ControlBacklog(0, datetime.now(UTC)))


class Scene:
    def __init__(self, directory):
        self.runner = Runner(directory / "events.sqlite3")
        self.runner.running = [FIRST, TESTNET, LIVE, OTHER]
        self.clients = {a.trading_mode: _client(a) for a in self.runner.running}
        self.consumer = control.RunnerControlConsumerV1(
            command_runtime=object(), policy_authenticator=object(), state_store=self.runner.store
        )
        self.hearing = self.consumer._hearing
        self.logs = RunnerRuntimeLogEmitter(
            emitter=self.runner.emitter,
            capability=SimpleNamespace(binding_status="validated"),
            redactor=RuntimeLogRedactor(),
        )
        self.reporter = CommandChannelReporter(
            control=self.consumer,
            clients=self.clients,
            deployments=lambda: [SimpleNamespace(authority=a) for a in self.runner.running],
            logs=self.logs,
        )

    def messages(self):
        return [fact["message"] for _, fact in self.runner.facts()]


async def test_each_mode_reports_only_its_own_interruption_and_its_end(tmp_path):
    scene = Scene(tmp_path)
    scene.hearing.update(live=_late(), testnet=_late(320), sandbox=_late(30))
    for _ in range(3):
        await scene.reporter.observe()
    facts = scene.runner.facts()
    assert len(facts) == 2
    assert {instance for instance, _ in facts} == {
        str(LIVE.deployment_instance_id),
        str(TESTNET.deployment_instance_id),
    }
    for _, fact in facts:
        assert fact["kind"] == "RunnerRuntimeLogFact.v1"
        assert fact["component"] == "custos.command_channel"
        assert (fact["level"], fact["message"]) == ("ERROR", LOST)
        assert fact["structured_fields"]["interruption_id"] == fact["correlation_id"]
        assert "diagnostic" not in json.dumps(fact)
    _catch_up(scene.hearing["live"])
    await scene.reporter.observe()
    await scene.reporter.observe()
    assert scene.messages() == [LOST, LOST, BACK]
    records = scene.runner.facts()
    live = [f for i, f in records if i == str(LIVE.deployment_instance_id)]
    assert live[0]["correlation_id"] == live[1]["correlation_id"]
    assert live[1]["level"] == "INFO"
    scene.hearing["live"] = _late()
    await scene.reporter.observe()
    assert scene.runner.facts()[-1][1]["correlation_id"] != live[0]["correlation_id"]
    with sqlite3.connect(scene.runner.database) as connection:
        rows = connection.execute("SELECT payload FROM runner_fact_outbox").fetchall()
    assert len(rows) == 4
    assert all(json.loads(row[0])["signature"] for row in rows)


async def test_no_report_borrows_a_deployment_or_infers_recovery_from_startup(tmp_path):
    scene = Scene(tmp_path)
    scene.hearing["live"] = _late()
    scene.runner.running = [
        FIRST,
        TESTNET,
        replace(LIVE, tenant_id="other"),
        replace(LIVE, runner_id=uuid4()),
    ]
    await scene.reporter.observe()
    assert scene.messages() == []
    scene.runner.running = [LIVE]
    await scene.reporter.observe()
    scene.hearing.clear()
    await scene.reporter.observe()
    scene.hearing["live"] = control._Hearing()
    await scene.reporter.observe()
    scene.hearing["live"].left_at(control._Moment(), ControlBacklog(1, datetime.now(UTC)))
    await scene.reporter.observe()
    assert scene.messages() == [LOST]
    scene.hearing["live"].dealt_with(1)
    await scene.reporter.observe()
    assert scene.messages() == [LOST, BACK]


async def test_subscription_replacement_needs_its_own_operator_review(tmp_path):
    scene = Scene(tmp_path)
    client = scene.clients["live"]
    first = datetime.now(UTC)
    client._notice_another_consumer(first)
    client._notice_another_consumer(first)
    await scene.reporter.observe()
    assert not scene.messages()
    client._notice_another_consumer(first + timedelta(seconds=5))
    await scene.reporter.observe()
    scene.hearing["live"] = _late()
    await scene.reporter.observe()
    _catch_up(scene.hearing["live"])
    await scene.reporter.observe()
    assert scene.messages() == [REPLACED, LOST, BACK]
    assert "interruption_id" not in scene.runner.facts()[0][1]["structured_fields"]


@pytest.mark.parametrize("failure", [LOST, BACK])
async def test_failed_outbox_write_is_retried_in_order(tmp_path, monkeypatch, failure):
    scene = Scene(tmp_path)
    scene.hearing["live"] = _late()
    emit = scene.logs.emit
    tries = []

    async def fail_once(authority, **event):
        if event["message"] == failure:
            tries.append(event["correlation_id"])
            if len(tries) == 1:
                raise OSError("private diagnostic")
        return await emit(authority, **event)

    monkeypatch.setattr(scene.logs, "emit", fail_once)
    await scene.reporter.observe()
    _catch_up(scene.hearing["live"])
    await scene.reporter.observe()
    await scene.reporter.observe()
    assert scene.messages() == [LOST, BACK]
    assert len(tries) == 2 and tries[0] == tries[1]


async def test_the_monitor_stops_without_waiting_for_another_command(tmp_path):
    scene = Scene(tmp_path)
    scene.hearing["testnet"] = _late()
    stop = asyncio.Event()
    task = asyncio.create_task(scene.reporter.run(stop))
    try:
        async with asyncio.timeout(3):
            while not scene.messages():
                await asyncio.sleep(0.01)
    finally:
        stop.set()
        await asyncio.wait_for(task, 1)
    assert scene.messages() == [LOST]


@pytest.mark.asyncio
async def test_a_duplicate_across_the_first_poll_cannot_pay_for_a_queued_stop(tmp_path):
    scene = Scene(tmp_path)
    client = scene.clients["live"]
    started = datetime.now(UTC)
    client.startup_backlog = ControlBacklog(2, started)
    hearing = scene.hearing["live"] = control._Hearing()
    asks = 0

    async def fresh():
        nonlocal asks
        asks += 1
        return ControlBacklog(3, started)

    client.control_backlog = fresh
    waiting = asyncio.create_task(scene.consumer.wait_for_startup(client))
    try:
        hearing.dealt_with(19)
        hearing.left_at(control._Moment(), ControlBacklog(1, started))
        hearing.dealt_with(19)
        await asyncio.sleep(0)
        assert not waiting.done()
        assert asks == 0
        hearing.dealt_with(21)
        assert await asyncio.wait_for(waiting, timeout=1)
        assert asks == 1
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


@pytest.mark.asyncio
async def test_recovery_cannot_borrow_progress_or_a_replacement_subscription(tmp_path):
    scene = Scene(tmp_path)
    client = scene.clients["live"]
    started = datetime.now(UTC)
    client.startup_backlog = ControlBacklog(1, started)
    hearing = scene.hearing["live"] = control._Hearing()
    other = scene.hearing["testnet"] = control._Hearing()

    async def another():
        return ControlBacklog(0, started + timedelta(minutes=1))

    client.control_backlog = another
    waiting = asyncio.create_task(scene.consumer.wait_for_startup(client))
    other.dealt_with(10)
    await asyncio.sleep(0)
    assert not waiting.done()
    hearing.dealt_with(11)
    assert not await asyncio.wait_for(waiting, timeout=1)
    client.startup_backlog = ControlBacklog(0, started)
    client.consumer_replaced_at = started + timedelta(minutes=1)
    assert not await scene.consumer.wait_for_startup(client)


@pytest.mark.asyncio
async def test_no_pending_commands_allow_recovery_without_a_second_query(tmp_path):
    scene = Scene(tmp_path)
    client = scene.clients["live"]
    assert not await scene.consumer.wait_for_startup(client)
    client.startup_backlog = ControlBacklog(0, datetime.now(UTC))
    assert await scene.consumer.wait_for_startup(client)


@pytest.mark.asyncio
async def test_a_shrinking_backlog_cannot_replace_an_unheard_stop(tmp_path):
    scene = Scene(tmp_path)
    client = scene.clients["live"]
    started = datetime.now(UTC)
    client.startup_backlog = ControlBacklog(2, started)
    hearing = scene.hearing["live"] = control._Hearing()

    async def fresh():
        return ControlBacklog(0, started)

    client.control_backlog = fresh
    waiting = asyncio.create_task(scene.consumer.wait_for_startup(client))
    await asyncio.sleep(0)
    hearing.left_at(control._Moment(), ControlBacklog(1, started))
    # Two later deliveries cannot pay for the command that disappeared.
    hearing.dealt_with(50)
    hearing.dealt_with(51)
    assert not await asyncio.wait_for(waiting, timeout=1)


@pytest.mark.asyncio
async def test_startup_rechecks_the_same_consumer_after_a_transient_read_error(tmp_path):
    scene = Scene(tmp_path)
    scene.consumer._ask_secs = 0.01
    client = scene.clients["live"]
    started = datetime.now(UTC)
    client.startup_backlog = ControlBacklog(1, started)
    hearing = scene.hearing["live"] = control._Hearing()
    attempts = 0

    async def read():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimeoutError
        return ControlBacklog(0, started)

    client.control_backlog = read
    hearing.dealt_with(9)
    assert await asyncio.wait_for(scene.consumer.wait_for_startup(client), timeout=1)
    assert attempts == 2
