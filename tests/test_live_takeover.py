"""A released Binance deployment goes on only as the generation that was released.

Real store, real lifecycle and real coordinator, as in ``test_live_admission_runtime``. The
release itself is given: what the store answers for one is tested with the real signatures in
``test_opening_release_ack_transaction``.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from custos.contracts.deployment import canonical_deployment_spec_digest
from custos.core.engine_lifecycle import (
    LiveTakeoverRefused,
    LiveTakeoverUnavailable,
)
from custos.core.engine_protocol import EngineDependencyUnavailable
from custos.core.runner_command_intake import CommandDeliveryPolicy
from custos.core.runner_command_runtime import RunnerCommandRuntimeStatus
from tests import test_runner_replacement_failure_modes as replacement
from tests.live_admission_fixture import Host, running_image
from tests.signed_file_fixture import Authority
from tests.test_live_admission_runtime import Live, expire, live_command

REFUSED = "live_takeover_refused:new_generation_unsupported"


def spot_command(*, mutate_event: Any = None) -> tuple[bytes, str, Any]:
    def spot(event: dict[str, Any]) -> None:
        spec = event["payload"]["deployment_spec"]
        assert spec["execution_config"]["connector"] == "binance_perpetual"
        spec["execution_config"]["connector"] = "binance"
        event["payload"]["deployment_spec_digest"] = canonical_deployment_spec_digest(spec)
        if mutate_event is not None:
            mutate_event(event)

    return live_command(mutate_event=spot)


@pytest.fixture(scope="module")
def authority() -> Authority:
    return Authority()


def scenario(
    tmp_path: Path, authority: Authority, monkeypatch: pytest.MonkeyPatch, command: Any
) -> Live:
    monkeypatch.setattr(replacement, "_verified_command", command)
    running_image(monkeypatch, tmp_path)
    return Live(tmp_path, Host(tmp_path / "host", authority))


@pytest.fixture
def live(tmp_path: Path, authority: Authority, monkeypatch: pytest.MonkeyPatch) -> Live:
    return scenario(tmp_path, authority, monkeypatch, live_command)


class Takeover:
    """Answers each settlement of the books with the next outcome; the last one repeats."""

    def __init__(self, *outcomes: Exception | None) -> None:
        self.outcomes = list(outcomes) or [None]
        self.settled: list[tuple[int, str, str]] = []
        self.steps: list[str] = []
        # What comparing the running engine ends in.
        self.found: Exception | None = None

    async def settle(self, *, verified: Any, runtime_spec: Any, credential: Any) -> None:
        self.settled.append(
            (verified.command.generation, runtime_spec["connector"], credential["api_key"])
        )
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if outcome is not None:
            raise outcome
        self.steps.append("settle")

    async def begin(self, *, verified: Any, restart_count: int) -> None:
        self.steps.append(f"begin:{restart_count}")

    async def confirm(self, *, verified: Any, runtime_spec: Any, credential: Any) -> None:
        self.steps.append("confirm")
        if self.found is not None:
            raise self.found

    async def finish(self, *, verified: Any) -> None:
        self.steps.append("finish")


def settles(live: Live, *outcomes: Exception | None) -> Takeover:
    takeover = live.supervisor._position_takeover = Takeover(*outcomes)
    return takeover


def released(live: Live, generation: int | None) -> None:
    async def answer(instance: object) -> int | None:
        assert instance == live.first.command.deployment_instance_id
        return generation

    live.store.load_released_generation = answer


@pytest.mark.asyncio
async def test_a_newer_generation_of_a_released_deployment_is_refused_for_good(live: Live) -> None:
    await live.start_first_generation()
    live.running_at_signing.clear()
    released(live, 1)
    live.keys_read = 0

    result, delivery = await live.deliver_once(1)

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert result.reason_code == REFUSED
    assert delivery.events[-1] == "term"
    assert live.keys_read == 0, "the key is not read for a command that cannot start"
    # The older generation ends before the refusal is signed, and nothing takes its place.
    assert live.engine.events == ["stop"]
    assert live.running_at_signing == [False]
    assert live.second_generation_facts() == [("retry_exhausted", "stopped")]
    assert live.supervised_generation is None
    await live.finish()


@pytest.mark.asyncio
async def test_it_is_refused_also_when_the_runner_ended_before_it_was_signed(live: Live) -> None:
    await live.start_first_generation()
    released(live, 1)
    await live.restart_runner()

    live.coordinator.schedule_recovery(live.second)
    await live.coordinator.recoveries_settled()

    assert live.engine.events == []
    assert live.keys_read == 0
    assert live.row()["quarantine_reason"] == REFUSED
    await live.finish()


@pytest.mark.asyncio
async def test_the_admission_is_judged_first(live: Live) -> None:
    await live.start_first_generation()
    released(live, 1)
    expire(live)
    result, _ = await live.deliver_once(1)
    assert result.reason_code == "live_admission_refused:promotion_receipt_expired"
    await live.finish()


@pytest.mark.asyncio
@pytest.mark.parametrize("generation", [None, 2])
async def test_what_was_not_released_before_starts(live: Live, generation: int | None) -> None:
    await live.start_first_generation()
    released(live, generation)
    takeover = settles(live)
    result = await live.deliver()
    assert result.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
    assert live.engine.events == ["stop", "deploy"]
    # What never traded has no books to settle.
    assert len(takeover.settled) == (0 if generation is None else 1)
    await live.finish()


@pytest.mark.asyncio
async def test_the_released_generation_comes_back_after_a_crash_and_a_restart(live: Live) -> None:
    await live.run_first()
    released(live, 1)
    first, own = (1, "binance_perpetual", replacement.KEY_A), settles(live)
    await live.crash()
    assert live.engine.events == ["stop", "deploy"]
    assert own.settled == [first]

    await live.restart_runner()
    own = settles(live)
    await live.recover()
    assert live.engine.events[-1] == "deploy"
    assert own.settled == [first]
    assert live.row() == {"desired_status": "applied", "quarantine_reason": None}
    await live.finish()


@pytest.mark.asyncio
async def test_a_runner_that_ends_during_every_takeover_runs_out_of_restarts(live: Live) -> None:
    await live.run_first()
    released(live, 1)
    for _ in range(2):
        await runner_ends_while_taking_over(live)
        assert "deploy" in live.engine.events
        assert live.row()["quarantine_reason"] is None
    assert live.restarts == ["engine_missing_after_restart"]
    await live.restart_runner()
    settles(live)
    await live.recover()
    assert "deploy" not in live.engine.events
    assert live.row()["quarantine_reason"] == "restart_budget_exhausted:process_recovery"
    await live.finish()


@pytest.mark.asyncio
async def test_a_restart_is_counted_once_however_often_it_is_tried(live: Live) -> None:
    await live.run_first()
    released(live, 1)
    await runner_ends_while_taking_over(live)
    await live.restart_runner()
    settles(live)
    asked: list[object] = []

    async def key_reading(*_asked: Any) -> None:
        # After the restart is counted, and before anything is started.
        asked.append(None)
        if len(asked) < 4:
            raise EngineDependencyUnavailable("venue_unavailable")

    live.supervisor._require_venue_credential_restrictions = key_reading
    # The command is tried again by the recovery itself.
    live.coordinator._recovery_retry_delay = lambda _command, _error, tries: (
        0.0 if tries < 5 else None
    )
    await live.recover()
    assert len(asked) == 4
    assert live.engine.events[-1] == "deploy"
    assert live.restarts == ["engine_missing_after_restart"]
    assert live.row()["quarantine_reason"] is None
    await live.finish()


async def start_again(live: Live, path: str, takeover: Takeover | None) -> None:
    """The released generation comes back: after its engine crashed, or with a new runner."""
    if path == "runner":
        await live.restart_runner()
    live.keys_read = 0
    live.supervisor._position_takeover = takeover
    await (live.recover() if path == "runner" else live.crash())


async def runner_ends_while_taking_over(live: Live) -> None:
    """A new runner comes as far as comparing the running engine, and is killed there."""
    await live.restart_runner()
    takeover = settles(live)
    reached = asyncio.Event()

    async def confirm(**_running: Any) -> None:
        reached.set()
        await asyncio.Event().wait()

    takeover.confirm = confirm  # type: ignore[method-assign]
    live.coordinator.schedule_recovery(live.first)
    done = asyncio.create_task(live.coordinator.recoveries_settled())
    waits = asyncio.create_task(reached.wait())
    await asyncio.wait({done, waits}, return_when=asyncio.FIRST_COMPLETED, timeout=5)
    waits.cancel()
    # Killed: whatever the ending process would still write is not written.
    write = live.store._outbox._connect
    live.store._outbox._connect = lambda: (_ for _ in ()).throw(OSError("killed"))
    await live.coordinator.close_recoveries()
    live.store._outbox._connect = write
    await asyncio.gather(done, return_exceptions=True)


async def reaches(done: Any) -> None:
    """The supervision goes on by itself; wait until it has come this far."""
    for _ in range(200):
        if done():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("the supervision did not come this far")


PATHS = pytest.mark.parametrize("path", ["engine", "runner"])


@PATHS
@pytest.mark.asyncio
async def test_a_difference_ends_the_deployment_and_leaves_its_position(
    live: Live, path: str
) -> None:
    await live.run_first()
    released(live, 1)
    deployed = live.engine.events.count("deploy")
    takeover = Takeover(LiveTakeoverRefused("position_mismatch"))
    await start_again(live, path, takeover)

    assert len(takeover.settled) == 1, "a difference is not read a second time"
    assert live.keys_read == 1, "the key is judged before anything else is asked with it"
    assert live.engine.events.count("deploy") == (deployed if path == "engine" else 0)
    assert live.row()["quarantine_reason"] == "live_takeover_refused:position_mismatch"
    await live.finish()


@PATHS
@pytest.mark.asyncio
async def test_a_reading_that_failed_is_repeated_and_spends_no_restart(
    live: Live, path: str
) -> None:
    await live.run_first()
    released(live, 1)
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    takeover = Takeover(
        LiveTakeoverUnavailable("venue_timeout"),
        LiveTakeoverUnavailable("venue_refused_1003", 45.0),
        None,
    )
    if path == "runner":
        await live.restart_runner()
    live.supervisor._position_takeover, live.supervisor._sleep = takeover, sleep
    await (live.recover() if path == "runner" else live.crash())

    assert len(takeover.settled) == 3
    # The policy's own back-off, unless the venue asked for longer.
    assert [wait for wait in waits if wait >= 1] == [10.0, 45.0]
    assert live.engine.events[-1] == "deploy"
    assert live.row()["desired_status"] == "applied"
    assert len(live.restarts) == 1, "the crash itself, and nothing for the readings"
    await live.finish()


@PATHS
@pytest.mark.asyncio
async def test_an_account_that_stays_unreadable_ends_the_deployment(live: Live, path: str) -> None:
    await live.run_first()
    released(live, 1)
    takeover = Takeover(LiveTakeoverUnavailable("venue_unavailable"))
    deployed = live.engine.events.count("deploy")
    await start_again(live, path, takeover)

    assert len(takeover.settled) == CommandDeliveryPolicy().max_deliver
    assert live.engine.events.count("deploy") == (deployed if path == "engine" else 0)
    assert live.row()["quarantine_reason"] == ("live_takeover_refused:venue_snapshot_unavailable")
    await live.finish()


@PATHS
@pytest.mark.asyncio
async def test_a_venue_that_asks_for_days_is_not_waited_for(live: Live, path: str) -> None:
    await live.run_first()
    released(live, 1)
    takeover = Takeover(LiveTakeoverUnavailable("venue_refused_1003", 86_400.0), None)
    await start_again(live, path, takeover)
    assert len(takeover.settled) == 1
    assert live.row()["quarantine_reason"] == ("live_takeover_refused:venue_snapshot_unavailable")
    await live.finish()


@PATHS
@pytest.mark.asyncio
async def test_the_books_are_settled_before_every_attempt(live: Live, path: str) -> None:
    """A stop can fill while a start fails, and the next attempt must not miss it."""
    await live.run_first()
    released(live, 1)
    if path == "runner":
        await live.restart_runner()
    takeover = settles(live, None, LiveTakeoverRefused("position_mismatch"))
    deploy, deployed = live.engine.deploy, []

    async def fails(*arguments: Any) -> str:
        deployed.append(len(takeover.settled))
        if len(deployed) == 1:
            raise RuntimeError("the venue did not answer")
        return await deploy(*arguments)

    live.engine.deploy = fails  # type: ignore[method-assign]
    await (live.recover() if path == "runner" else live.crash())
    assert deployed == [1]
    assert len(takeover.settled) == 2
    assert live.row()["quarantine_reason"] == "live_takeover_refused:position_mismatch"
    await live.finish()


@PATHS
@pytest.mark.asyncio
async def test_without_a_way_to_settle_it_does_not_go_on(live: Live, path: str) -> None:
    await live.run_first()
    released(live, 1)
    await start_again(live, path, None)
    assert live.row()["quarantine_reason"] == "live_takeover_refused:unsupported_takeover_scope"
    await live.finish()


@PATHS
@pytest.mark.asyncio
async def test_a_position_is_taken_over_around_the_start_of_the_engine(
    live: Live, path: str
) -> None:
    await live.run_first()
    released(live, 1)
    if path == "runner":
        await live.restart_runner()
    takeover = settles(live)
    deploy, commit = live.engine.deploy, live.supervisor._commit_engine_ready

    async def deploys(*arguments: Any) -> str:
        takeover.steps.append("deploy")
        return await deploy(*arguments)

    async def commits(**fields: Any) -> Any:
        takeover.steps.append("ready")
        return await commit(**fields)

    live.engine.deploy = deploys  # type: ignore[method-assign]
    live.supervisor._commit_engine_ready = commits  # type: ignore[method-assign]
    await (live.recover() if path == "runner" else live.crash())
    await reaches(lambda: takeover.steps[-1:] == ["finish"])
    steps = [step.partition(":")[0] for step in takeover.steps]
    assert steps == ["settle", "begin", "deploy", "confirm", "ready", "finish"]
    assert live.row()["quarantine_reason"] is None
    await live.finish()


@pytest.mark.asyncio
async def test_a_slow_comparison_is_not_an_engine_that_did_not_start(live: Live) -> None:
    await live.run_first()
    released(live, 1)
    await live.restart_runner()
    takeover = settles(live)
    config = live.supervisor._config
    live.supervisor._config = replace(config, readiness_timeout_secs=0.05)
    leases = []
    refresh = live.store.record_in_progress_lease

    async def confirms(**_fields: Any) -> None:
        leases.append(refreshed[-1])
        await asyncio.sleep(0.15)
        takeover.steps.append("confirm")

    refreshed: list[int] = []

    async def refreshes(**fields: Any) -> Any:
        refreshed.append(fields["lease_until_ns"])
        return await refresh(**fields)

    live.store.record_in_progress_lease = refreshes
    takeover.confirm = confirms  # type: ignore[method-assign]
    await live.recover()
    assert takeover.steps[-2:] == ["confirm", "finish"]
    assert live.engine.events.count("deploy") == 1
    assert len(refreshed) == 3 and leases == refreshed[2:], "the wait has a lease of its own"
    await live.finish()


@PATHS
@pytest.mark.asyncio
async def test_a_node_that_holds_something_else_is_stopped_and_not_started_again(
    live: Live, path: str
) -> None:
    await live.run_first()
    released(live, 1)
    if path == "runner":
        await live.restart_runner()
    takeover = settles(live)
    takeover.found = LiveTakeoverRefused("post_start_mismatch")
    before = len(live.engine.events)
    await (live.recover() if path == "runner" else live.crash())
    await reaches(lambda: live.row()["quarantine_reason"] is not None)
    assert takeover.steps[-1] == "confirm"
    events = live.engine.events[before:]
    assert events.count("deploy") == 1
    assert events[-1] == "stop"
    row = live.row()
    assert row["quarantine_reason"] == "live_takeover_refused:post_start_mismatch"
    assert row["desired_status"] == "quarantined"
    await live.finish()


@PATHS
@pytest.mark.asyncio
async def test_a_start_that_has_no_history_is_not_a_takeover(live: Live, path: str) -> None:
    await live.run_first()
    released(live, None)
    if path == "runner":
        await live.restart_runner()
    takeover = settles(live)
    await (live.recover() if path == "runner" else live.crash())
    assert (takeover.settled, takeover.steps) == ([], [])
    await live.finish()


@pytest.mark.asyncio
async def test_other_connectors_replace_a_generation_as_before(
    tmp_path: Path, authority: Authority, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = scenario(tmp_path, authority, monkeypatch, spot_command)
    await live.start_first_generation()
    released(live, 1)
    result = await live.deliver()
    assert result.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
    await live.finish()


@pytest.mark.parametrize(
    ("connector", "mode", "taken_over"),
    [
        ("binance_perpetual", "live", True),
        ("binance_perpetual", "testnet", True),
        ("binance_perpetual", "sandbox", False),
        ("binance", "live", False),
        ("sodex_perpetual", "live", False),
    ],
)
def test_the_rule_covers_binance_perpetual_on_a_real_account(connector, mode, taken_over) -> None:
    from custos.core.engine_lifecycle import takes_a_position_over

    assert takes_a_position_over({"connector": connector}, mode) is taken_over
