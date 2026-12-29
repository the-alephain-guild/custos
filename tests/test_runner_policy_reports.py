"""What the control plane hears of a runner's safety policy, through real signed facts."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from custos.cli._daemon import _run_safety_policy_reports
from custos.core import runner_safety_policy_report as report
from custos.core.runner_control_consumer import RunnerControlConsumerV1
from custos.core.runner_fact import (
    RunnerFactEmitter,
    RunnerFactIdentity,
    RunnerStateAuthorityError,
)
from custos.core.runner_safety_policy_report import RunnerSafetyPolicyReporter
from custos.core.runtime_log_fact import RunnerRuntimeLogEmitter, RuntimeLogRedactor
from tests.test_runner_policy_revisions import COMMANDS, KEY, _Channel, _Commands, _policy, _sent
from tests.test_runner_policy_runtime import (
    TENANT_ID,
    _policy_authenticator,
    _PolicyClient,
    _store,
)
from tests.test_runner_runtime_log_fact_identity import _authority

FIRST = replace(_authority(), tenant_id=TENANT_ID)
SECOND = replace(FIRST, deployment_instance_id=UUID("20000000-0000-4000-8000-000000000009"))
TESTNET = replace(
    FIRST,
    trading_mode="testnet",
    deployment_instance_id=UUID("20000000-0000-4000-8000-000000000008"),
)


class Runner:
    def __init__(self, database: Path) -> None:
        self.database = database
        self.store = _store(database)
        self.running = [FIRST]
        self.restart()

    def restart(self) -> None:
        """A new process on the same state."""
        self.emitter = RunnerFactEmitter(
            self.store._outbox,
            RunnerFactIdentity(Ed25519PrivateKey.generate(), "policy-report-test"),
            lambda: None,
        )
        self.reporter = RunnerSafetyPolicyReporter(
            deployments=lambda: [SimpleNamespace(authority=row) for row in self.running],
            logs=RunnerRuntimeLogEmitter(
                emitter=self.emitter,
                capability=SimpleNamespace(binding_status="validated"),
                redactor=RuntimeLogRedactor(),
            ),
            policies=self.store,
        )

    async def receive(self, *messages: tuple[str, bytes]) -> _Channel:
        channel = _Channel(*messages)
        consumer = RunnerControlConsumerV1(
            command_runtime=_Commands(),
            policy_authenticator=_policy_authenticator(KEY),
            state_store=self.store,
            policy_reporter=self.reporter,
        )
        await consumer.run(
            client=_PolicyClient(), subscription=channel, stop=SimpleNamespace(is_set=lambda: False)
        )
        return channel

    def facts(self) -> list[tuple[str, dict]]:
        with sqlite3.connect(self.database) as connection:
            rows = connection.execute("SELECT payload FROM runner_fact_outbox ORDER BY rowid")
            batches = [json.loads(row[0]) for row in rows]
        return [
            (batch["deployment_instance_id"], fact) for batch in batches for fact in batch["facts"]
        ]

    def said(self) -> list[tuple[str, str | None, int | None, int | None]]:
        return [
            (
                fields["outcome"],
                fields["reason_code"],
                fields["revision"],
                fields["in_use_revision"],
            )
            for fields in (fact["structured_fields"] for _, fact in self.facts())
        ]


@pytest.fixture
def runner(tmp_path: Path) -> Runner:
    return Runner(tmp_path / "runner-state.sqlite3")


@pytest.mark.asyncio
async def test_each_outcome_names_what_came_and_what_is_in_use(runner) -> None:
    broken = (_sent(_policy(4))[0], b"{}")
    await runner.receive(
        _sent(_policy(1)),
        _sent(_policy(3)),
        _sent(_policy(2)),
        _sent(_policy(3, max_total="501")),
        broken,
        *COMMANDS,
    )

    assert runner.said() == [
        ("accepted", None, 1, 1),
        ("accepted_with_gap", None, 3, 3),
        ("superseded", None, 2, 3),
        ("refused", "same_revision_differs", 3, 3),
        ("refused", "invalid_schema", None, 3),
    ]
    levels = [fact["level"] for _, fact in runner.facts()]
    assert levels == ["INFO", "WARN", "INFO", "ERROR", "ERROR"]


@pytest.mark.asyncio
async def test_a_report_carries_exactly_the_agreed_fields(runner) -> None:
    await runner.receive(_sent(_policy(1)))
    revoked = _policy(2, status="revoked")
    await runner.receive(_sent(revoked))

    instance, fact = runner.facts()[-1]
    assert instance == str(FIRST.deployment_instance_id)
    assert (fact["kind"], fact["component"], fact["message"]) == (
        "RunnerRuntimeLogFact.v1",
        "custos.safety_policy",
        "runner_safety_policy_reported",
    )
    named = {
        "policy_id": str(revoked.policy.policy_id),
        "revision": 2,
        "policy_digest": revoked.policy.policy_digest,
    }
    assert fact["structured_fields"] == {
        "outcome": "accepted",
        "reason_code": None,
        "trading_mode": "sandbox",
        **named,
        "policy_status": "revoked",
        **{f"in_use_{name}": value for name, value in named.items()},
        "in_use_status": "revoked",
        "signed_envelope_digest": hashlib.sha256(_sent(revoked)[1]).hexdigest(),
    }


@pytest.mark.asyncio
async def test_a_message_that_comes_again_is_reported_once(runner) -> None:
    await runner.receive(_sent(_policy(2)))
    for _ in range(3):
        await runner.receive(_sent(_policy(2)), _sent(_policy(1)), (_sent(_policy(4))[0], b"{}"))
        runner.restart()

    assert [row[0] for row in runner.said()] == ["accepted_with_gap", "superseded", "refused"]


@pytest.mark.asyncio
async def test_a_repeat_does_not_reach_the_outbox_again(runner, monkeypatch) -> None:
    emit, asked = runner.emitter.emit, []

    async def counting(authority, facts):
        asked.append(authority)
        return await emit(authority, facts)

    monkeypatch.setattr(runner.emitter, "emit", counting)
    await runner.receive(_sent(_policy(2)))
    for _ in range(3):
        await runner.receive(_sent(_policy(1)))
        await runner.reporter.introduce()

    assert len(asked) == 3
    assert sorted(row[0] for row in runner.said()) == ["accepted_with_gap", "in_use", "superseded"]


@pytest.mark.asyncio
async def test_a_policy_the_store_will_never_take_is_reported_as_refused(
    runner, monkeypatch
) -> None:
    async def refuse(_verified):
        raise RunnerStateAuthorityError("another scope")

    monkeypatch.setattr(runner.store, "record_verified_runner_safety_policy", refuse)
    await runner.receive(_sent(_policy(1)))

    assert runner.said() == [("refused", "store_refused", 1, None)]


@pytest.mark.asyncio
async def test_what_is_remembered_has_a_bound_and_a_repeat_still_counts_once(
    runner, monkeypatch
) -> None:
    monkeypatch.setattr(report, "_REMEMBERED", 1)
    await runner.receive(_sent(_policy(3)))
    for _ in range(2):
        await runner.receive(_sent(_policy(1)), _sent(_policy(2)))

    assert len(runner.reporter._reported) == 1
    assert [row[0] for row in runner.said()] == ["accepted_with_gap", "superseded", "superseded"]


@pytest.mark.asyncio
async def test_every_deployment_of_the_mode_reports_and_no_other(runner) -> None:
    runner.running = [FIRST, SECOND, TESTNET]
    await runner.receive(_sent(_policy(1)))

    assert [instance for instance, _ in runner.facts()] == [
        str(FIRST.deployment_instance_id),
        str(SECOND.deployment_instance_id),
    ]


@pytest.mark.asyncio
async def test_a_deployment_names_the_policy_in_use_once_in_each_process(runner) -> None:
    runner.running = []
    await runner.receive(_sent(_policy(1)))
    await runner.reporter.introduce()
    assert runner.facts() == [], "nothing runs that could say it"

    runner.running = [FIRST]
    for _ in range(3):
        await runner.reporter.introduce()
    assert runner.said() == [("in_use", None, None, 1)]
    assert runner.facts()[0][1]["structured_fields"]["signed_envelope_digest"] is None

    runner.restart()
    await runner.reporter.introduce()
    assert runner.said() == [("in_use", None, None, 1)] * 2

    # The next generation of the deployment is another authority, and says so itself.
    runner.running = [replace(FIRST, generation=8)]
    await runner.reporter.introduce()
    assert len(runner.said()) == 3


@pytest.mark.asyncio
async def test_a_mode_without_a_policy_says_that_none_is_in_use(runner) -> None:
    runner.running = [TESTNET]
    await runner.reporter.introduce()

    ((_, fact),) = runner.facts()
    fields = fact["structured_fields"]
    assert fields["trading_mode"] == "testnet"
    assert [value for name, value in fields.items() if name.startswith("in_use_")] == [None] * 4


@pytest.mark.asyncio
async def test_a_report_that_fails_holds_nothing_up_and_is_made_later(runner, monkeypatch) -> None:
    emit, fails = runner.emitter.emit, [True]

    async def failing(authority, facts):
        if fails[0]:
            raise OSError("disk")
        return await emit(authority, facts)

    monkeypatch.setattr(runner.emitter, "emit", failing)
    channel = await runner.receive(_sent(_policy(1)), *COMMANDS)
    await runner.reporter.introduce()
    assert channel.settled == ["ack"] * 3
    assert runner.facts() == []

    fails[0] = False
    await runner.reporter.introduce()
    assert runner.said() == [("in_use", None, None, 1)]


@pytest.mark.asyncio
async def test_a_message_is_settled_before_it_is_reported(runner) -> None:
    channel_state: list[list[str]] = []

    class Reporter:
        async def received(self, *_args, **_kwargs) -> None:
            channel_state.append(list(channel.settled))

    runner.reporter = Reporter()
    channel = _Channel(_sent(_policy(2)), _sent(_policy(1)), (_sent(_policy(4))[0], b"{}"))
    consumer = RunnerControlConsumerV1(
        command_runtime=_Commands(),
        policy_authenticator=_policy_authenticator(KEY),
        state_store=runner.store,
        policy_reporter=runner.reporter,
    )
    await consumer.run(
        client=_PolicyClient(), subscription=channel, stop=SimpleNamespace(is_set=lambda: False)
    )
    assert channel_state == [["ack"], ["ack", "ack"], ["ack", "ack", "term"]]


@pytest.mark.asyncio
async def test_the_daemon_keeps_introducing_new_deployments_until_it_stops() -> None:
    stop, rounds = asyncio.Event(), []

    async def introduce() -> None:
        rounds.append(1)
        if len(rounds) == 3:
            stop.set()

    await asyncio.wait_for(
        _run_safety_policy_reports(
            stop, reporter=SimpleNamespace(introduce=introduce), interval_secs=0.001
        ),
        5,
    )
    assert len(rounds) == 3
