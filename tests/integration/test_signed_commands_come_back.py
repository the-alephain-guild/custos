"""Signed commands reach the runner again after a real broker has lost its control consumer.

The broker, its permissions, the client, the control consumer, the store and the health document
are real, and the connections of the runner go over a wire that a test can cut. The runner may do
no more at the broker than its issued profile says. The engine is played.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import nats
import pytest
from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy
from structlog.testing import capture_logs

from custos.cli._daemon import _publish_runtime_readiness, _start_command_intake
from custos.cli.subcommands.health import _health
from custos.core.live_admission import not_admitted
from custos.core.nats_client import CrucibleNatsClient
from custos.core.nats_transport import (
    DevelopmentLocalNatsConnectionProfile,
    _expected_permission_profile,
)
from custos.core.readiness import ReadinessFile, read_health_file
from custos.core.runner_control_consumer import JetStreamCommandDelivery
from custos.core.runner_fact import RunnerFactJetStreamPublisher
from tests._signed_lane import TENANT, SignedLane, until
from tests.integration.test_runner_fact_publication import _run, _wait_ready
from tests.test_runner_fact_store import RUNNER_ID

_PERMITTED = _expected_permission_profile(TENANT, RUNNER_ID, "sandbox")

pytestmark = [pytest.mark.integration, pytest.mark.docker]


@contextlib.contextmanager
def _broker(directory: Path) -> Iterator[str]:
    """The address of one of its own, which goes with the test. Whoever does not say who it is
    gets what a runner is permitted."""
    if os.environ.get("CUSTOS_RUN_SIGNED_COMMANDS_JETSTREAM") != "1":
        pytest.skip("set CUSTOS_RUN_SIGNED_COMMANDS_JETSTREAM=1 to exercise JetStream")
    permissions = {
        way: {rule: _PERMITTED[f"{way}_{rule}"] for rule in ("allow", "deny")}
        for way in ("publish", "subscribe")
    }
    users = [
        {"user": "control-plane", "password": "control-plane"},
        {"user": "runner", "password": "runner", "permissions": permissions},
    ]
    config = directory / "nats.conf"
    config.write_text(
        f"jetstream {{}}\nno_auth_user: runner\nauthorization: {json.dumps({'users': users})}\n"
    )
    name = f"custos-signed-{uuid4().hex}"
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
        "-v",
        f"{config}:/etc/signed-commands.conf:ro",
        # Exercise the production broker version locally without pulling images.
        (
            "nats:2.15.4-alpine@sha256:fa092d225d8f01cf6a2e8dd0cb51f2dc9457a4cabc47996c18eb1c0bd79aa523"
            if os.environ.get("CUSTOS_TEST_SIGNED_COMMANDS_NATS_215") == "1"
            else "nats:2.10-alpine"
        ),
        "-c",
        "/etc/signed-commands.conf",
    )
    try:
        _wait_ready(name)
        mapping = _run("docker", "port", name, "4222/tcp").stdout.strip()
        host, port = mapping.rsplit(":", 1)
        assert host == "127.0.0.1"
        yield f"nats://127.0.0.1:{int(port)}"
    finally:
        _run("docker", "stop", "-t", "1", name, check=False)


class _Wire:
    """Between the lane and the broker, which runs on whatever happens here."""

    def __init__(self, url: str) -> None:
        self._port = int(url.rsplit(":", 1)[1])
        self._open = True
        # The ends of the connections there are, and whether they still carry anything.
        self._carries: dict[asyncio.StreamWriter, bool] = {}

    async def __aenter__(self) -> _Wire:
        self._server = await asyncio.start_server(self._joined, "127.0.0.1", 0)
        self.url = f"nats://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *_: Any) -> None:
        self.cut()
        self._server.close()

    def cut(self) -> None:
        self._open = False
        for writer in self._carries:
            writer.close()
        self._carries.clear()

    def mend(self) -> None:
        self._open = True

    def goes_dead(self) -> None:
        """Both ends take their connection for open, and nothing passes. A new one works."""
        self._carries = dict.fromkeys(self._carries, False)

    async def _joined(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if not self._open:
            writer.close()
            return
        up_reader, up_writer = await asyncio.open_connection("127.0.0.1", self._port)
        self._carries.update({writer: True, up_writer: True})
        await asyncio.gather(self._carry(reader, up_writer), self._carry(up_reader, writer))

    async def _carry(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError):
            while data := await reader.read(65536):
                if self._carries.get(writer):
                    writer.write(data)
                    await writer.drain()


class _Runner:
    """The runner behind its wire, and the control plane at the broker."""

    def __init__(self, directory: Path, js: Any, wire: _Wire, **options: Any) -> None:
        self.js, self.wire = js, wire
        self.lane = SignedLane(directory, **options)
        self.ready_file = directory / "ready.json"
        self.profile = DevelopmentLocalNatsConnectionProfile(
            tenant_id=TENANT, runner_id=RUNNER_ID, nats_url=wire.url
        )
        self.agreed = self.profile.durable_config
        self.client = CrucibleNatsClient(
            connection_profile=self.profile,
            tenant_id=TENANT,
            runner_id=str(RUNNER_ID),
            machine_credential=SimpleNamespace(
                tenant_id=TENANT, runner_id=RUNNER_ID, assert_active=lambda: None
            ),
        )

    # ---- what the control plane does

    async def makes_the_stream(self) -> None:
        await self.js.add_stream(
            name=self.agreed["stream_name"], subjects=list(self.agreed["filter_subjects"])
        )

    async def makes_the_consumer(self, **changes: Any) -> None:
        await self.js.add_consumer(
            self.agreed["stream_name"],
            ConsumerConfig(
                **{
                    "durable_name": self.agreed["durable_name"],
                    "deliver_subject": self.agreed["delivery_subject"],
                    "filter_subjects": list(self.agreed["filter_subjects"]),
                    "deliver_policy": DeliverPolicy.ALL,
                    "ack_policy": AckPolicy.EXPLICIT,
                    "max_ack_pending": 1,
                    **changes,
                }
            ),
        )

    async def loses_the_consumer(self) -> None:
        await self.js.delete_consumer(self.agreed["stream_name"], self.agreed["durable_name"])

    async def publishes(self, *messages: tuple[str, bytes]) -> None:
        for subject, data in messages:
            await self.js.publish(subject, data)

    async def everything_dealt_with(self) -> None:
        ends = time.monotonic() + 20
        while True:
            info = await self.js.consumer_info(
                self.agreed["stream_name"], self.agreed["durable_name"]
            )
            if not info.num_pending and not info.num_ack_pending:
                return
            assert time.monotonic() < ends, "the runner did not get through"
            await asyncio.sleep(0.05)

    async def makes_everything_anew(self, **changes: Any) -> None:
        await self.js.delete_stream(self.agreed["stream_name"])
        await self.makes_the_stream()
        await self.makes_the_consumer(**changes)

    # ---- what the runner does

    def listeners(self) -> int:
        """How many subscriptions of the runner get what the consumer delivers."""
        return [each.subject for each in self.client._nc._subs.values()].count(
            self.agreed["delivery_subject"]
        )

    async def facts_told(self) -> int:
        """How many batches of facts have reached the broker, with none left behind."""
        while any(await self.lane.outbox.pending_counts()):
            await asyncio.sleep(0.05)
        return (await self.js.stream_info("FACTS")).state.messages

    def passes(self) -> bool:
        return _health(SimpleNamespace(ready_file=self.ready_file, json=False)) == 0

    def reason(self) -> str:
        return (read_health_file(self.ready_file) or {})["commands"]["reason"] or ""

    async def runs_on(self, seconds: float) -> None:
        events, ends = list(self.lane.engine.events), time.monotonic() + seconds
        while time.monotonic() < ends:
            await asyncio.sleep(0.2)
            assert self.lane.engine.running and self.lane.engine.events == events

    async def stops_within(self, seconds: float) -> None:
        began = time.monotonic()
        await until(lambda: not self.lane.engine.running, timeout=seconds)
        print(f"stopped after {time.monotonic() - began:.1f} s")


@contextlib.asynccontextmanager
async def _runner(url: str, directory: Path, **options: Any) -> AsyncIterator[_Runner]:
    """A runner that has heard to run generation 1, and does."""
    control_plane = await nats.connect(url, user="control-plane", password="control-plane")
    stop, tasks = asyncio.Event(), []
    try:
        async with _Wire(url) as wire:
            js = control_plane.jetstream()
            await js.add_stream(name="FACTS", subjects=["crucible.runner.fact.v1.>"])
            runner = _Runner(directory, js, wire, **{"ask_secs": 1.0, **options})
            lane = runner.lane
            await runner.makes_the_stream()
            await runner.makes_the_consumer()
            await runner.publishes(lane.next_policy(), lane.command(1))
            publisher = RunnerFactJetStreamPublisher(
                connection_profiles={"sandbox": runner.profile},
                outbox=lane.outbox,
                runner_id=RUNNER_ID,
                authority_guard=lambda: None,
            )
            await runner.client.connect()
            await publisher.connect("sandbox")
            tasks = [
                asyncio.create_task(publisher.run(stop)),
                *await _start_command_intake(
                    state_store=lane.store,
                    command_runtime=lane.runtime,
                    capability=None,
                    control_consumer=lane.control,
                    clients={"sandbox": runner.client},
                    enabled_modes=("sandbox",),
                    stop=stop,
                ),
                asyncio.create_task(
                    _publish_runtime_readiness(
                        stop,
                        readiness=ReadinessFile(
                            runner.ready_file,
                            tenant_id=TENANT,
                            runner_id=str(RUNNER_ID),
                            credential_id="00000000-0000-4000-8000-000000000001",
                            credential_version=1,
                            credential_valid_until="2099-01-01T00:00:00Z",
                            machine_key_id="machine-key",
                        ),
                        live_admission=not_admitted(),
                        fact_outbox=lane.outbox,
                        clients={"sandbox": runner.client},
                        transport_profiles={},
                        fact_publisher=publisher,
                        control=lane.control,
                        artifact_cache_dir=directory / "cache",
                        artifact_activation_dir=directory / "activations",
                        artifact_quarantine_dir=directory / "quarantine",
                        interval_seconds=0.5,
                    )
                ),
            ]
            await until(lambda: lane.engine.running, timeout=20)
            await runner.everything_dealt_with()
            await until(runner.passes, timeout=5)
            yield runner
            assert not any(task.done() for task in tasks)
            stop.set()
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=20)
            await lane.close()
            await publisher.close()
            await runner.client.close()
    finally:
        stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await control_plane.close()


def _plays(tmp_path: Path, scenario: Callable[[str], Any]) -> None:
    with _broker(tmp_path) as url:
        asyncio.run(scenario(url))


def test_a_stop_after_the_consumer_was_deleted_and_made_again_is_carried_out(
    tmp_path: Path,
) -> None:
    async def scenario(url: str) -> None:
        async with _runner(url, tmp_path) as runner:
            with pytest.raises((nats.errors.Error, TimeoutError)):
                # The runner is held to its permissions: the stream is none of its business.
                await runner.client._js.stream_info(runner.agreed["stream_name"])
            lane = runner.lane
            await runner.publishes(lane.next_policy(), lane.command(2))
            await runner.everything_dealt_with()
            told = await runner.facts_told()
            await runner.loses_the_consumer()
            await until(lambda: not lane.control.bound, timeout=10)
            await runner.runs_on(3)
            await runner.makes_the_consumer()
            await until(lambda: lane.control.bound, timeout=10)
            await runner.everything_dealt_with()
            await runner.runs_on(2)
            assert runner.listeners() == 1
            assert await runner.facts_told() == told and lane.deployed == 2
            await runner.publishes(lane.command(3, "stopped"))
            await runner.stops_within(5)
            await runner.everything_dealt_with()
            told = await runner.facts_told()
            # Its stream of facts is closed now, and everything comes once more.
            await runner.loses_the_consumer()
            await until(lambda: not lane.control.bound, timeout=10)
            await runner.makes_the_consumer()
            await runner.everything_dealt_with()
            assert await runner.facts_told() == told
            assert not lane.engine.running and lane.deployed == 2
            await until(runner.passes, timeout=20)

    _plays(tmp_path, scenario)


def test_the_health_check_fails_while_the_consumer_is_away_and_the_engine_runs_on(
    tmp_path: Path,
) -> None:
    async def scenario(url: str) -> None:
        async with _runner(url, tmp_path, health_grace_secs=8.0) as runner:
            await runner.runs_on(4)
            assert runner.passes()
            began = time.monotonic()
            await runner.loses_the_consumer()
            await runner.publishes(runner.lane.command(2, "stopped"))
            await runner.runs_on(5)
            assert runner.passes(), "it has its grace"
            await until(lambda: not runner.passes(), timeout=6)
            print(f"said after {time.monotonic() - began:.1f} s")
            assert "the broker does not have the consumer" in runner.reason()
            await runner.runs_on(5)
            assert not runner.passes()
            await runner.makes_the_consumer()
            await runner.stops_within(5)
            await until(runner.passes, timeout=10)

    _plays(tmp_path, scenario)


def test_a_stream_that_was_made_anew_is_heard(tmp_path: Path) -> None:
    async def scenario(url: str) -> None:
        async with _runner(url, tmp_path) as runner:
            await runner.js.delete_stream(runner.agreed["stream_name"])
            await until(lambda: not runner.lane.control.bound, timeout=10)
            await runner.makes_the_stream()
            await runner.runs_on(3)
            await runner.makes_the_consumer()
            await until(lambda: runner.lane.control.bound, timeout=10)
            # Its numbers begin anew, and so do those of the messages.
            await runner.publishes(runner.lane.command(1), runner.lane.command(2, "stopped"))
            await runner.stops_within(5)
            assert runner.lane.deployed == 1

    _plays(tmp_path, scenario)


def test_a_consumer_that_is_not_the_agreed_one_is_left_alone(tmp_path: Path) -> None:
    async def scenario(url: str) -> None:
        async with _runner(url, tmp_path, health_grace_secs=4.0) as runner:
            await runner.loses_the_consumer()
            await runner.makes_the_consumer(max_ack_pending=5)
            await until(lambda: not runner.passes(), timeout=15)
            assert "does not match" in runner.reason() and runner.lane.engine.running
            await runner.loses_the_consumer()
            await runner.makes_the_consumer()
            await until(runner.passes, timeout=15)
            await runner.publishes(runner.lane.command(2, "stopped"))
            await runner.stops_within(5)

    _plays(tmp_path, scenario)


def test_a_stop_after_the_connection_was_cut_is_carried_out(tmp_path: Path) -> None:
    async def scenario(url: str) -> None:
        async with _runner(url, tmp_path) as runner:
            runner.wire.cut()
            await runner.runs_on(12)
            assert not runner.passes()
            runner.wire.mend()
            await runner.publishes(runner.lane.command(2, "stopped"))
            await runner.stops_within(30)
            assert runner.lane.deployed == 1
            await until(runner.passes, timeout=20)

    _plays(tmp_path, scenario)


def test_a_connection_that_only_seems_to_be_there_is_found_out(tmp_path: Path) -> None:
    async def scenario(url: str) -> None:
        async with _runner(url, tmp_path) as runner:
            runner.wire.goes_dead()
            await runner.publishes(runner.lane.command(2, "stopped"))
            await runner.stops_within(75)

    _plays(tmp_path, scenario)


def test_a_stop_that_went_with_its_stream_between_two_looks_is_said_to_be_lost(
    tmp_path: Path,
) -> None:
    async def scenario(url: str) -> None:
        async with _runner(url, tmp_path, ask_secs=2.0, health_grace_secs=8.0) as runner:
            with capture_logs() as logs:
                # All of it is over before the broker is asked again.
                await runner.loses_the_consumer()
                await runner.publishes(runner.lane.command(2, "stopped"))
                await runner.makes_everything_anew()
                await runner.runs_on(5)
            said = [each for each in logs if each["event"] == "runner_control_consumer_replaced"]
            assert len(said) == 1 and said[0]["log_level"] == "error"
            assert "without an outcome may be lost" in said[0]["detail"]
            assert "runner_control_subscription_lost" not in [each["event"] for each in logs]
            assert runner.listeners() == 1 and runner.passes()
            await runner.publishes(runner.lane.command(2, "stopped"))
            await runner.stops_within(5)

    _plays(tmp_path, scenario)


def test_a_runner_that_keeps_up_passes_though_there_is_always_something_new(
    tmp_path: Path,
) -> None:
    async def scenario(url: str) -> None:
        async with _runner(url, tmp_path, ask_secs=0.5, health_grace_secs=4.0) as runner:
            backlog, found = runner.client.control_backlog, []

            async def asked() -> Any:
                await runner.publishes(runner.lane.command_nobody_signed())
                found.append(await backlog())
                return found[-1]

            runner.client.control_backlog = asked
            for _ in range(5):
                await runner.runs_on(2)
                assert runner.passes(), runner.reason()
            assert len(found) > 10 and all(each.messages for each in found)

    _plays(tmp_path, scenario)


@pytest.mark.parametrize("killed", [False, True])
def test_a_stream_made_anew_under_a_stop_that_is_carried_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, killed: bool
) -> None:
    """The stop is written down, and its acknowledgement goes to another stream, or nowhere for
    the runner is killed first. The control plane publishes again what it had published."""

    async def takes_commands(runner: _Runner, stop: asyncio.Event) -> list[asyncio.Task]:
        await runner.client.connect()
        return await _start_command_intake(
            state_store=runner.lane.store,
            command_runtime=runner.lane.runtime,
            capability=None,
            control_consumer=runner.lane.control,
            clients={"sandbox": runner.client},
            enabled_modes=("sandbox",),
            stop=stop,
        )

    async def scenario(url: str) -> None:
        control_plane = await nats.connect(url, user="control-plane", password="control-plane")
        stop, tasks = asyncio.Event(), []
        try:
            async with _Wire(url) as wire:
                runner = _Runner(tmp_path, control_plane.jetstream(), wire, ask_secs=0.5)
                lane, stopped = runner.lane, (2, "stopped", "applied")
                published = [lane.next_policy(), lane.command(1), lane.command(2, "stopped")]
                await runner.makes_the_stream()
                await runner.makes_the_consumer(ack_wait=2)
                await runner.publishes(*published[:2])
                tasks = await takes_commands(runner, stop)
                await until(lambda: lane.engine.running, timeout=20)
                await runner.everything_dealt_with()

                at_it, goes_on, dies = asyncio.Event(), asyncio.Event(), asyncio.Event()
                engine_stop, acknowledge = lane.engine.stop, JetStreamCommandDelivery.ack

                async def slow(instance: str) -> None:
                    at_it.set()
                    await goes_on.wait()
                    await engine_stop(instance)

                async def killed_first(_delivery: Any) -> None:
                    dies.set()
                    await asyncio.Event().wait()

                lane.engine.stop = slow
                await runner.publishes(published[2])
                await asyncio.wait_for(at_it.wait(), timeout=10)
                await runner.makes_everything_anew(ack_wait=2)
                await runner.publishes(*published)
                if killed:
                    monkeypatch.setattr(JetStreamCommandDelivery, "ack", killed_first)
                goes_on.set()
                await until(lambda: lane.facts().count(stopped) == 1, timeout=10)
                if killed:
                    await asyncio.wait_for(dies.wait(), timeout=10)
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    wire.cut()
                    await runner.client._nc.close()
                    wire.mend()
                    monkeypatch.setattr(JetStreamCommandDelivery, "ack", acknowledge)
                    runner = _Runner(tmp_path, runner.js, wire, ask_secs=0.5, after=lane)
                    lane = runner.lane
                    tasks = await takes_commands(runner, stop)
                await runner.everything_dealt_with()
                assert not lane.engine.running and lane.facts().count(stopped) == 1
                again = [] if killed else ["deploy", "stop"]
                assert lane.engine.events == again, "nothing is done for what comes again"
                assert runner.listeners() == 1
                await runner.publishes(lane.next_policy())
                await runner.everything_dealt_with()
                policy = await lane.store.load_recorded_runner_safety_policy("sandbox")
                assert policy.policy.revision == 2, "what follows is heard"
                assert not any(task.done() for task in tasks)
                stop.set()
                await asyncio.wait_for(asyncio.gather(*tasks), timeout=20)
                await lane.close()
                await runner.client.close()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await control_plane.close()

    _plays(tmp_path, scenario)


def test_a_missing_command_channel_reports_over_the_surviving_fact_path(tmp_path: Path) -> None:
    from custos.core.command_channel_report import CommandChannelReporter
    from custos.core.runner_fact import RunnerFactEmitter
    from custos.core.runtime_log_fact import RunnerRuntimeLogEmitter, RuntimeLogRedactor
    from tests.test_runner_fact_store import _runner_authority, _verified_command

    async def scenario(url: str) -> None:
        async with _runner(url, tmp_path, ask_secs=0.2, health_grace_secs=1.5) as runner:
            lane = runner.lane
            authority = _runner_authority(_verified_command()[2])
            identity = lane.store._signing_identity  # noqa: SLF001 - the running lane's signer
            reporter = CommandChannelReporter(
                control=lane.control,
                clients={"sandbox": runner.client},
                deployments=lambda: (
                    [SimpleNamespace(authority=authority)] if lane.engine.running else []
                ),
                logs=RunnerRuntimeLogEmitter(
                    emitter=RunnerFactEmitter(lane.outbox, identity, lambda: None),
                    capability=SimpleNamespace(binding_status="validated"),
                    redactor=RuntimeLogRedactor(),
                ),
            )
            await runner.loses_the_consumer()
            await until(lambda: not runner.passes(), timeout=8)
            await reporter.observe()
            await reporter.observe()
            await runner.makes_the_consumer()
            await until(lambda: lane.control.channel_status("sandbox").confirmed, timeout=10)
            await reporter.observe()
            await reporter.observe()
            assert lane.engine.running
            last = await asyncio.wait_for(runner.facts_told(), timeout=10)
            reports = []
            for seq in range(1, last + 1):
                message = await runner.js.get_msg("FACTS", seq=seq)
                batch = json.loads(message.data)
                for fact in batch["facts"]:
                    if fact.get("component") == "custos.command_channel":
                        assert batch["signature"] and batch["trading_mode"] == "sandbox"
                        assert batch["runner_id"] == str(RUNNER_ID)
                        reports.append(fact)
            assert [fact["message"] for fact in reports] == [
                "runner_commands_unheard",
                "runner_control_consumer_replaced",
                "runner_commands_heard_again",
            ]
            assert reports[0]["correlation_id"] == reports[-1]["correlation_id"]
            await runner.publishes(lane.command(2, "stopped"))
            await runner.stops_within(10)

    _plays(tmp_path, scenario)


@pytest.mark.parametrize("queued_stop", [True, False])
def test_restart_hears_the_initial_backlog_before_recovering_running(
    tmp_path: Path, queued_stop: bool
) -> None:
    """The broker already accepted the stop before the new process subscribes."""

    async def scenario(url: str) -> None:
        plane = await nats.connect(url, user="control-plane", password="control-plane")
        tasks = []
        stop = asyncio.Event()
        release = asyncio.Event()
        try:
            async with _Wire(url) as wire:
                old = _Runner(tmp_path, plane.jetstream(), wire, ask_secs=0.2)
                await old.makes_the_stream()
                await old.makes_the_consumer(ack_wait=3)
                await old.publishes(old.lane.next_policy(), old.lane.command(1))

                from tests.test_runner_command_runtime_failure_modes import _InstanceCapability
                from tests.test_runner_fact_store import _verified_command

                _, _, verified = _verified_command()
                cap = _InstanceCapability(
                    {
                        verified.command.deployment_instance_id: verified.command.deployment_spec_digest
                    }
                )

                async def begin(runner: _Runner):
                    await runner.client.connect()
                    return await _start_command_intake(
                        state_store=runner.lane.store,
                        command_runtime=runner.lane.runtime,
                        capability=cap,
                        control_consumer=runner.lane.control,
                        clients={"sandbox": runner.client},
                        enabled_modes=("sandbox",),
                        stop=stop,
                    )

                tasks = await begin(old)
                await until(lambda: old.lane.engine.running, timeout=10)
                await old.everything_dealt_with()
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await old.client._nc.close()
                await old.lane.close()
                runner = _Runner(tmp_path, old.js, wire, ask_secs=0.2, after=old.lane)
                lane = runner.lane
                # A policy ahead of the stop must not release the stale start.
                await runner.publishes(lane.next_policy())
                if queued_stop:
                    await runner.publishes(lane.command(2, "stopped"))
                arrival = asyncio.Event()
                process = lane.control._process

                async def delayed(client, delivery):
                    if not queued_stop or delivery.subject == lane.command(2, "stopped")[0]:
                        arrival.set()
                        await release.wait()
                    await process(client, delivery)

                lane.control._process = delayed
                tasks = await begin(runner)
                await asyncio.wait_for(arrival.wait(), timeout=5)
                await asyncio.sleep(0.3)
                before = lane.deployed
                release.set()
                await runner.everything_dealt_with()
                await asyncio.wait_for(lane.runtime.recoveries_settled(), timeout=5)
                if queued_stop:
                    assert lane.facts().count((2, "stopped", "applied")) == 1
                    assert not lane.engine.running
                    assert lane.deployed == 0, lane.engine.events
                    await runner.publishes(lane.command(1))
                    await runner.everything_dealt_with()
                    assert lane.deployed == 0
                else:
                    await until(lambda: lane.engine.running)
                    assert lane.deployed == 1
                assert before == 0, "recovered before consuming the initial queue"
                stop.set()
                await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
                await lane.close()
                await runner.client.close()
        finally:
            release.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await plane.close()

    _plays(tmp_path, scenario)
