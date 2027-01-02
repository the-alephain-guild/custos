"""What the local commands change, against the real store, lifecycle and coordinator.

The node's side is a host that records what it is told; that a boundary refuses entries and
passes closes is tested with the boundary.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from custos.cli import _daemon
from custos.core import deployment_controls, planned_restart, reduce_only
from custos.core.deployment_controls import DeploymentControls
from custos.core.runner_control import (
    ControlOutcomeUnknown,
    ControlRefused,
    ControlUnavailable,
    RunnerControlServer,
    control_address,
    send_command,
)
from custos.core.runtime_log_fact import RunnerRuntimeLogEmitter, RuntimeLogRedactor
from tests.test_live_admission_runtime import Live
from tests.test_live_takeover import Takeover, authority, live, reaches  # noqa: F401 - fixtures

WHO = {"operator": "night-shift", "reason": "looked at the venue"}


class Node:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.taking_over = False
        self.identity: UUID | None = None
        self.stop: dict[str, str] | None = None

    def drawdown_stop(self, _instance: str) -> dict[str, str] | None:
        return self.stop

    def reset_drawdown_peak(self, _instance: str, *, operator: str, reason: str) -> dict[str, Any]:
        self.calls.append(("reset", (operator, reason)))
        self.stop = None
        return {"peak_before": "1000", "equity": "890", "waits_for_next_day": False}

    def takeover_in_progress(self, _instance: str) -> bool:
        return self.taking_over

    def enter_reduce_only(self, _instance: str, identity: UUID) -> None:
        self.calls.append(("enter", identity))
        self.identity = identity

    def leave_reduce_only(self, _instance: str, identity: UUID) -> None:
        self.calls.append(("leave", identity))
        if self.identity == identity:
            self.identity = None

    def withdraw_added_exposure(self, _instance: str, _reason: str) -> int | None:
        self.calls.append(("withdraw", None))
        return 1

    def new_exposure_refusals(self, _instance: str) -> tuple[str, ...]:
        return ("breaker_frozen", *(("reduce_only",) if self.identity else ()))


class Desk:
    """The commands of one runner process with one running deployment."""

    def __init__(self, live: Live) -> None:  # noqa: F811
        self.live, self.node = live, Node()
        self.instance = live.first.command.deployment_instance_id
        self.differ: tuple[str, ...] = ()
        self.compared = 0
        self.not_admitted: str | None = None
        self.controls = DeploymentControls(
            runtime=live.coordinator,
            host=self.node,
            store=live.store,
            authority_for=live.store._authority_resolver,
            compose=RunnerRuntimeLogEmitter(
                emitter=None,  # type: ignore[arg-type]
                capability=SimpleNamespace(binding_status="validated"),  # type: ignore[arg-type]
                redactor=RuntimeLogRedactor(),
            ).compose,
            differences=self.differences,
            restart_refusal=self.restart_refusal,
        )

    async def restart_refusal(self) -> str | None:
        return self.not_admitted

    async def plan(self, **changed: Any) -> Any:
        return await self.controls.plan_restart({"cause": "host_maintenance", **WHO, **changed})

    def restarts(self) -> int:
        with sqlite3.connect(self.live.database) as connection:
            (count,) = connection.execute(
                "SELECT restart_count FROM applied_deployments"
            ).fetchone()
        return count

    async def new_runner(self) -> None:
        """The runner ends, and another process brings the deployment back."""
        self.live.coordinator._engine_supervisions.clear()
        await self.live.restart_runner()
        self.controls._runtime = self.live.coordinator
        self.live.supervisor._position_takeover = Takeover()
        await self.live.recover()
        given_up = self.live.row()["quarantine_reason"] is not None
        assert given_up is not ("deploy" in self.live.engine.events)

    async def differences(self, running: Any) -> tuple[str, ...]:
        assert running.credential["api_key"]
        assert "api_key" not in repr(running)
        self.compared += 1
        return self.differ

    async def takeover_differences(
        self, *, verified: Any, runtime_spec: Any, credential: Any
    ) -> tuple[str, ...]:
        running = self.live.coordinator.running_deployment(self.instance)
        assert (verified, runtime_spec) == (running.verified, running.runtime_spec)
        assert credential == running.credential
        return await self.differences(running)

    def authority(self, verified: Any) -> Any:
        return self.live.store._authority_resolver(verified)

    async def enter(self, **changed: Any) -> Any:
        arguments = {"deployment_instance_id": str(self.instance), **WHO, **changed}
        return await self.controls.enter_reduce_only(arguments)

    async def release(self, identity: Any, **changed: Any) -> Any:
        arguments = {
            "deployment_instance_id": str(self.instance),
            "generation": 1,
            "takeover_id": str(identity),
            **WHO,
            **changed,
        }
        return await self.controls.release_reduce_only(arguments)

    def take_over(self) -> UUID:
        """What the commit that continues a release leaves behind."""
        identity = uuid4()
        with self.live.store._outbox.scoped_connection(write=True) as connection:
            reduce_only.enter(connection, self.instance, 1, identity, "takeover")
        self.node.enter_reduce_only(str(self.instance), identity)
        return identity

    def in_force(self) -> UUID | None:
        entered = self.live.store.load_reduce_only_sync(self.instance)
        return None if entered is None else entered.takeover_id

    def signed(self, about: str = "reduce_only") -> list[dict[str, Any]]:
        with sqlite3.connect(self.live.database) as connection:
            rows = connection.execute(
                "SELECT payload FROM runner_fact_outbox ORDER BY source_seq_start"
            ).fetchall()
        facts = [fact for row in rows for fact in json.loads(bytes(row[0]))["facts"]]
        return [fact for fact in facts if str(fact.get("message", "")).startswith(about)]


@pytest.fixture
async def desk(live: Live) -> Any:  # noqa: F811
    await live.run_first()
    yield Desk(live)
    await live.finish()


async def refused(call: Any) -> str:
    with pytest.raises(ControlRefused) as error:
        await call
    return error.value.code


async def test_a_released_takeover_is_on_the_record_and_can_be_asked_twice(desk: Desk) -> None:
    identity = desk.take_over()
    assert await desk.release(identity) == {
        "takeover_id": str(identity),
        "changed": True,
        # A freeze has its own command.
        "still_refused_by": ["breaker_frozen"],
    }
    assert desk.in_force() is None
    assert desk.node.calls[-1] == ("leave", identity)
    (fact,) = desk.signed()
    assert (fact["level"], fact["component"], fact["message"]) == (
        "WARN",
        "custos.reduce_only",
        "reduce_only_released",
    )
    assert fact["structured_fields"] == {"takeover_id": str(identity), **WHO}
    with sqlite3.connect(desk.live.database) as connection:
        row = connection.execute(
            "SELECT released_by, release_reason FROM runner_reduce_only"
        ).fetchone()
    assert row == (WHO["operator"], WHO["reason"])

    again = await desk.release(identity, reason="asked once more")
    assert again["changed"] is False
    assert len(desk.signed()) == 1


async def test_only_what_is_in_force_now_can_be_released(desk: Desk) -> None:
    earlier = desk.take_over()
    await desk.release(earlier)
    later = desk.take_over()
    # Also one released in its time: it says nothing about the takeover since.
    assert await refused(desk.release(earlier)) == "takeover_id_not_current"
    assert await refused(desk.release(uuid4())) == "takeover_id_not_current"
    assert await refused(desk.release(later, generation=2)) == "generation_not_current"
    assert (
        await refused(desk.release(later, deployment_instance_id=str(uuid4())))
        == "deployment_not_running"
    )
    assert (desk.in_force(), desk.node.identity) == (later, later)
    assert len(desk.signed()) == 1
    await desk.release(later)
    assert await refused(desk.release(uuid4())) == "reduce_only_not_in_force"
    # The older of two that ended was not the last word on this deployment.
    assert await refused(desk.release(earlier)) == "reduce_only_not_in_force"


async def test_unconfirmed_protection_keeps_the_restriction_and_refuses_planned_restart(
    desk: Desk,
) -> None:
    identity = desk.take_over()
    desk.differ = ("position_protection_unconfirmed",)
    assert await refused(desk.release(identity)) == "position_protection_unconfirmed"
    assert await refused(desk.plan()) == "position_protection_unconfirmed"
    assert desk.in_force() == desk.node.identity == identity
    assert not desk.signed()


async def test_positions_that_differ_now_keep_it_reduce_only(desk: Desk) -> None:
    identity = desk.take_over()
    desk.differ = ("post_start_mismatch:BTCUSDT",)
    assert await refused(desk.release(identity)) == "positions_differ"
    assert (desk.in_force(), desk.compared, desk.signed()) == (identity, 1, [])
    desk.differ = ()
    await desk.release(identity)


async def test_a_release_waits_for_no_start_stop_or_takeover(desk: Desk) -> None:
    identity = desk.take_over()
    desk.node.taking_over = True
    assert await refused(desk.release(identity)) == "deployment_busy"
    desk.node.taking_over = False
    async with desk.live.coordinator.holding(desk.instance) as held:
        assert held
        busy = asyncio.wait_for(desk.release(identity), 1)
        assert await refused(busy) == "deployment_busy"
    # The crash is recorded; what follows it will enter again under its own id.
    with sqlite3.connect(desk.live.database) as connection:
        connection.execute("UPDATE applied_deployments SET observed_status='degraded'")
    assert await refused(desk.release(identity)) == "deployment_not_ready"
    assert (desk.in_force(), desk.compared) == (identity, 1)


async def test_a_change_that_cannot_be_signed_is_not_made(desk: Desk, monkeypatch) -> None:
    identity = desk.take_over()

    def full(*_arguments: Any, **_fields: Any) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(desk.live.store._outbox, "_enqueue_in_transaction", full)
        with pytest.raises(sqlite3.OperationalError):
            await desk.release(identity)
    assert (desk.in_force(), desk.node.identity) == (identity, identity)
    await desk.release(identity)

    monkeypatch.setattr(desk.live.store._outbox, "_enqueue_in_transaction", full)
    with pytest.raises(sqlite3.OperationalError):
        await desk.enter()
    # Not on the record, and all the same nothing may add to the position here.
    assert desk.in_force() is None
    assert desk.node.identity is not None


async def test_an_emergency_hold_during_account_comparison_invalidates_release(
    desk: Desk, monkeypatch
) -> None:
    identity = desk.take_over()
    comparing, proceed = asyncio.Event(), asyncio.Event()

    async def slow_check(_running: Any) -> tuple[str, ...]:
        comparing.set()
        await proceed.wait()
        return ()

    monkeypatch.setattr(desk.controls, "_differences", slow_check)
    release = asyncio.create_task(desk.release(identity))
    await asyncio.wait_for(comparing.wait(), 2)
    try:
        hold = await asyncio.wait_for(desk.enter(), 2)
        assert hold["takeover_id"] == str(identity)
        assert not hold["changed"]
    finally:
        proceed.set()
    assert await refused(release) == "deployment_busy"
    assert desk.in_force() == desk.node.identity == identity
    assert not desk.signed()
    assert all(call[0] != "leave" for call in desk.node.calls)
    assert (await desk.release(identity))["changed"] is True


async def test_an_emergency_hold_during_release_commit_reinstates_the_durable_limit(
    desk: Desk, monkeypatch
) -> None:
    identity = desk.take_over()
    writing, proceed = threading.Event(), threading.Event()
    original = deployment_controls.release

    def delayed_release(*args: Any, **kwargs: Any) -> bool:
        writing.set()
        assert proceed.wait(timeout=5)
        return original(*args, **kwargs)

    monkeypatch.setattr(deployment_controls, "release", delayed_release)
    release = asyncio.create_task(desk.release(identity))
    assert await asyncio.to_thread(writing.wait, 2)
    try:
        hold = asyncio.create_task(desk.enter())
        await asyncio.sleep(0)
        assert desk.node.identity not in (None, identity)
        assert ("withdraw", None) in desk.node.calls
    finally:
        proceed.set()
        result, renewed = await asyncio.gather(release, hold)
    assert result["changed"] and "reduce_only" in result["still_refused_by"]
    assert renewed["changed"]
    assert desk.node.identity == desk.in_force() == UUID(renewed["takeover_id"])
    assert desk.node.identity != identity
    assert [fact["message"] for fact in desk.signed()] == [
        "reduce_only_released",
        "reduce_only_entered",
    ]
    assert await refused(desk.release(identity)) == "takeover_id_not_current"


async def test_cancel_is_requested_even_when_the_hold_cannot_be_persisted(
    desk: Desk, monkeypatch
) -> None:
    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(desk.live.store._outbox, "_enqueue_in_transaction", fail)
    with pytest.raises(sqlite3.OperationalError):
        await desk.enter()
    assert ("withdraw", None) in desk.node.calls
    assert desk.node.identity is not None
    assert desk.in_force() is None and not desk.signed()


async def test_a_cancel_failure_does_not_prevent_the_signed_hold(desk: Desk, monkeypatch) -> None:
    def unreadable(*_args: Any) -> int:
        raise RuntimeError("venue unavailable")

    monkeypatch.setattr(desk.node, "withdraw_added_exposure", unreadable)
    hold = await desk.enter()
    assert hold["orders_that_could_still_add"] is None
    assert UUID(hold["takeover_id"]) == desk.in_force() == desk.node.identity
    assert [fact["message"] for fact in desk.signed()] == ["reduce_only_entered"]


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux abstract sockets")
async def test_control_socket_keeps_a_hold_renewed_during_release(desk: Desk, monkeypatch) -> None:
    comparing, proceed = asyncio.Event(), asyncio.Event()
    address = control_address(desk.live.database)
    server = RunnerControlServer(address, desk.controls.handlers())

    async def ask(command: str, **arguments: Any) -> Any:
        return await asyncio.to_thread(send_command, address, command, arguments)

    async def compare(_running: Any) -> tuple[str, ...]:
        comparing.set()
        await proceed.wait()
        return ()

    monkeypatch.setattr(desk.controls, "_differences", compare)
    await server.start()
    try:
        target = {"deployment_instance_id": str(desk.instance), **WHO}
        first = await ask("enter_reduce_only", **target)
        named = {**target, "generation": 1, "takeover_id": first["takeover_id"]}
        releasing = asyncio.create_task(ask("release_reduce_only", **named))
        try:
            await asyncio.wait_for(comparing.wait(), 3)
            renewed = await asyncio.wait_for(ask("enter_reduce_only", **target), 3)
            assert renewed["takeover_id"] == first["takeover_id"]
        finally:
            proceed.set()
        assert await refused(releasing) == "deployment_busy"
        [status] = (await ask("show"))["deployments"]
        assert status["reduce_only"]["takeover_id"] == first["takeover_id"]
        assert "reduce_only" in status["new_exposure_refused_by"]
        assert len(desk.signed()) == 1
        assert (await ask("release_reduce_only", **named))["changed"] is True
        assert desk.in_force() is desk.node.identity is None
    finally:
        await server.close()


async def test_a_request_is_recorded_and_withdraws_what_could_still_add(desk: Desk) -> None:
    answer = await desk.enter()
    identity = UUID(answer["takeover_id"])
    assert answer == {
        "takeover_id": str(identity),
        "changed": True,
        "orders_that_could_still_add": 1,
    }
    assert (desk.in_force(), desk.node.identity) == (identity, identity)
    assert [call[0] for call in desk.node.calls] == ["enter", "withdraw", "enter"]
    (fact,) = desk.signed()
    assert fact["message"] == "reduce_only_entered"

    # Asked again, also while a takeover's own is in force, it stays under the id it has.
    assert (await desk.enter())["changed"] is False
    later = desk.take_over()
    assert await desk.enter() == {
        "takeover_id": str(later),
        "changed": False,
        "orders_that_could_still_add": 1,
    }
    assert len(desk.signed()) == 1
    await desk.release(later)


async def test_a_request_does_not_wait_for_a_start_or_a_stop(desk: Desk) -> None:
    async with desk.live.coordinator.holding(desk.instance):
        answer = await asyncio.wait_for(desk.enter(), 1)
    assert answer["changed"] is True


async def test_what_is_in_force_is_shown_with_the_names_the_commands_need(desk: Desk) -> None:
    row = {
        "deployment_instance_id": str(desk.instance),
        "generation": 1,
        "new_exposure_refused_by": ["breaker_frozen"],
        "reduce_only": None,
        "drawdown_stop": None,
    }
    assert await desk.controls.show({}) == {"deployments": [row]}
    identity = desk.take_over()
    (shown,) = (await desk.controls.show({}))["deployments"]
    assert shown["reduce_only"] == {"takeover_id": str(identity), "cause": "takeover"}


STOP = {
    "stopped_at": "2026-12-24T03:00:00Z",
    "reason": "max_drawdown",
    "peak_equity": "1000",
    "equity": "895",
}


async def reset(desk: Desk, **changed: Any) -> Any:
    arguments = {
        "deployment_instance_id": str(desk.instance),
        "generation": 1,
        "stopped_at": STOP["stopped_at"],
        **WHO,
        **changed,
    }
    return await desk.controls.reset_drawdown_peak(arguments)


async def test_the_stop_that_is_shown_is_ended_and_that_is_on_the_record(desk: Desk) -> None:
    desk.node.stop = dict(STOP)
    ((shown),) = (await desk.controls.show({}))["deployments"]
    assert shown["drawdown_stop"] == STOP
    assert await reset(desk) == {
        "peak_before": "1000",
        "equity": "890",
        "waits_for_next_day": False,
        "signed": True,
        "still_refused_by": ["breaker_frozen"],
    }
    assert desk.node.calls == [("reset", tuple(WHO.values()))]
    (fact,) = desk.signed("drawdown_peak_reset")
    assert (fact["level"], fact["component"]) == ("WARN", "custos.drawdown_stop")
    assert fact["structured_fields"] == {
        "stopped_at": STOP["stopped_at"],
        "stopped_for": "max_drawdown",
        "peak_before": "1000",
        "equity": "890",
        "waits_for_next_day": False,
        **WHO,
    }
    assert await refused(reset(desk)) == "not_stopped"


async def test_a_reset_that_does_not_fit_what_stands_changes_nothing(desk: Desk) -> None:
    desk.node.stop = dict(STOP)
    # The stop somebody looked at has been ended, and there is another one since.
    assert await refused(reset(desk, stopped_at="2026-12-23T03:00:00Z")) == "stop_not_current"
    assert await refused(reset(desk, generation=2)) == "generation_not_current"
    desk.node.taking_over = True
    assert await refused(reset(desk)) == "deployment_busy"
    desk.node.taking_over = False
    async with desk.live.coordinator.holding(desk.instance):
        assert await refused(reset(desk)) == "deployment_busy"
    assert (desk.node.calls, desk.signed("drawdown")) == ([], [])


async def test_a_reset_that_could_not_be_signed_says_so(desk: Desk, monkeypatch) -> None:
    desk.node.stop = dict(STOP)

    def full(*_arguments: Any, **_fields: Any) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(desk.live.store._outbox, "_enqueue_in_transaction", full)
        assert (await reset(desk))["signed"] is False


async def test_an_announced_restart_is_used_once_and_counts_nothing(desk: Desk) -> None:
    ((row),) = (await desk.plan())["deployments"]
    assert (row["deployment_instance_id"], row["left"]) == (str(desk.instance), 2)
    # Announced again before it was used, it only gets more time.
    ((again),) = (await desk.plan())["deployments"]
    assert again["left"] == 2 and again["valid_until"] >= row["valid_until"]

    await desk.new_runner()
    assert desk.restarts() == 0
    assert desk.live.row() == {"desired_status": "applied", "quarantine_reason": None}
    await desk.new_runner()
    assert desk.restarts() == 1
    assert [fact["message"] for fact in desk.signed("planned_restart")] == [
        "planned_restart_registered",
        "planned_restart_registered",
        "planned_restart_used",
    ]


async def test_an_announcement_saves_the_restart_that_would_be_one_too_many(desk: Desk) -> None:
    for _ in range(2):
        await desk.new_runner()
    await desk.plan()
    await desk.new_runner()
    assert (desk.restarts(), desk.live.row()["quarantine_reason"]) == (2, None)
    await desk.new_runner()
    assert desk.live.row()["quarantine_reason"] == "restart_budget_exhausted:process_recovery"


async def test_an_announcement_ends_with_its_time_and_with_its_command(
    desk: Desk, monkeypatch
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(planned_restart, "VALID_FOR_NS", -1)
        await desk.plan()
    await desk.new_runner()
    assert desk.restarts() == 1
    await desk.plan()
    with sqlite3.connect(desk.live.database) as connection:
        connection.execute(
            "UPDATE runner_planned_restart SET command_fingerprint='other' WHERE outcome IS NULL"
        )
    await desk.new_runner()
    assert desk.restarts() == 2
    assert [fact["message"] for fact in desk.signed("planned_restart")] == [
        "planned_restart_registered",
        "planned_restart_lapsed",
    ] * 2


async def test_a_new_announcement_does_not_extend_one_that_ended(desk: Desk, monkeypatch) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(planned_restart, "VALID_FOR_NS", -1)
        await desk.plan()
    ((row),) = (await desk.plan())["deployments"]
    assert row["left"] == 1
    with sqlite3.connect(desk.live.database) as connection:
        connection.execute(
            "UPDATE runner_planned_restart SET command_fingerprint='other' WHERE outcome IS NULL"
        )
    ((row),) = (await desk.plan())["deployments"]
    assert row["left"] == 0
    await desk.new_runner()
    assert desk.restarts() == 0


async def test_an_announcement_does_not_count_on_top_of_a_crash_before_it(desk: Desk) -> None:
    await desk.plan()

    async def again(**fields: Any) -> int:
        return await desk.live.store.record_engine_restart(
            delivery_id="d",
            verified=desk.live.first,
            reason_code="crashed",
            lease_until_ns=time.time_ns() + 10**9,
            **fields,
        )

    # The engine crashed, and the runner ended before it was up again.
    assert await again() == 1
    assert await again(runner_restarted=True) == 1
    assert await again(runner_restarted=True) == 2


async def test_a_crash_of_the_engine_alone_does_not_use_the_announcement(desk: Desk) -> None:
    await desk.plan()
    desk.live.supervisor._position_takeover = Takeover()
    await desk.live.crash()
    await reaches(lambda: desk.restarts() == 1)
    await desk.new_runner()
    assert desk.restarts() == 1


async def test_a_generation_has_three_announcements(desk: Desk) -> None:
    for _ in range(3):
        await desk.plan()
        await desk.new_runner()
    assert desk.restarts() == 0
    assert await refused(desk.plan()) == "planned_restarts_used_up"


async def _unrecorded(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    def full(*_args: Any, **_kwargs: Any) -> None:
        raise sqlite3.OperationalError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(desk.live.store._outbox, "_enqueue_in_transaction", full)
        with pytest.raises(sqlite3.OperationalError):
            await desk.enter()
    assert desk.node.identity is not None
    assert desk.in_force() is None


async def test_hold_retry_saves_the_original_request_once_without_another_cancel(
    desk: Desk, monkeypatch
) -> None:
    await _unrecorded(desk, monkeypatch)
    assert await refused(desk.release(uuid4())) == "reduce_only_not_recorded"
    async with desk.live.coordinator.holding(desk.instance):
        await desk.controls.retry_unrecorded()
        assert desk.in_force() is None
    await desk.controls.retry_unrecorded()
    identity = desk.in_force()
    assert identity is not None and desk.node.identity == identity
    (fact,) = desk.signed()
    assert fact["structured_fields"] == {"takeover_id": str(identity), **WHO}
    assert desk.node.calls.count(("withdraw", None)) == 1
    await desk.release(identity)
    await desk.controls.retry_unrecorded()
    assert desk.in_force() is desk.node.identity is None
    assert [f["message"] for f in desk.signed()] == ["reduce_only_entered", "reduce_only_released"]


async def test_hold_retry_does_not_replace_a_new_takeover(desk: Desk, monkeypatch) -> None:
    await _unrecorded(desk, monkeypatch)
    current = desk.take_over()
    await desk.controls.retry_unrecorded()
    assert desk.node.identity == desk.in_force() == current
    assert desk.signed() == []
    await desk.release(current)
    await desk.controls.retry_unrecorded()
    assert desk.in_force() is None


async def test_hold_retry_stops_at_a_new_desired_command(desk: Desk, monkeypatch) -> None:
    from tests import test_runner_replacement_failure_modes as replacement
    from tests.test_live_admission_runtime import live_command

    await _unrecorded(desk, monkeypatch)

    def stop(event: dict[str, Any]) -> None:
        replacement._next_generation(event)
        event["payload"]["lifecycle_state"] = "stopped"

    _, _, newer = live_command(mutate_event=stop)
    await desk.live.store.record_desired_command(
        command=newer.command,
        command_fingerprint=newer.command_fingerprint,
        verification_receipt=newer.verification_receipt,
    )
    await desk.controls.retry_unrecorded()
    assert desk.in_force() is None and not desk.signed()
    assert desk.node.identity is not None


async def test_hold_retry_after_manual_recovery_never_reenters(desk: Desk, monkeypatch) -> None:
    await _unrecorded(desk, monkeypatch)
    signed = await desk.enter(operator="second-shift")
    await desk.release(UUID(signed["takeover_id"]))
    await desk.controls.retry_unrecorded()
    assert desk.in_force() is desk.node.identity is None
    assert len(desk.signed()) == 2


async def test_hold_retry_survives_another_failure_and_skips_successes(
    desk: Desk, monkeypatch
) -> None:
    await _unrecorded(desk, monkeypatch)
    with monkeypatch.context() as patch:

        def unavailable(*_args: Any, **_kwargs: Any) -> None:
            raise sqlite3.OperationalError("still full")

        patch.setattr(desk.live.store._outbox, "_enqueue_in_transaction", unavailable)
        await desk.controls.retry_unrecorded()
    assert desk.in_force() is None and desk.node.identity is not None
    await desk.controls.retry_unrecorded()
    await desk.controls.retry_unrecorded()
    assert len(desk.signed()) == 1
    assert desk.node.identity == desk.in_force()


async def test_planned_restart_waits_for_the_emergency_hold_record(desk: Desk, monkeypatch) -> None:
    def full(*_args: Any, **_kwargs: Any) -> None:
        raise sqlite3.OperationalError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(desk.live.store._outbox, "_enqueue_in_transaction", full)
        with pytest.raises(sqlite3.OperationalError):
            await desk.enter()
    assert desk.in_force() is None
    assert await refused(desk.plan()) == "reduce_only_not_recorded"
    assert not desk.signed("planned_restart")
    hold = await desk.enter()
    assert UUID(hold["takeover_id"]) == desk.in_force()
    assert (await desk.plan())["deployments"][0]["left"] == 2


async def test_a_restart_that_would_not_come_back_is_not_announced(desk: Desk) -> None:
    desk.not_admitted = "promotion_receipt_expiring"
    assert await refused(desk.plan()) == "restart_not_admitted"
    desk.not_admitted = None
    desk.differ = ("venue_unavailable",)
    assert await refused(desk.plan()) == "positions_differ"
    desk.differ = ()
    desk.node.taking_over = True
    assert await refused(desk.plan()) == "deployment_busy"
    desk.node.taking_over = False
    assert await refused(desk.plan(cause="promotion_receipt_renewed")) == "arguments_invalid"
    async with desk.live.coordinator.holding(desk.instance):
        assert await refused(desk.plan()) == "deployment_busy"
    assert desk.signed("planned_restart") == []
    desk.live.coordinator._engine_supervision_contexts.clear()
    assert await refused(desk.plan()) == "deployment_not_running"


async def test_the_restart_and_the_use_of_its_announcement_are_one_commit(
    desk: Desk, monkeypatch
) -> None:
    await desk.plan()

    def full(*_arguments: Any, **_fields: Any) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(desk.live.store._outbox, "_enqueue_in_transaction", full)
        with pytest.raises(sqlite3.OperationalError):
            await desk.live.store.record_engine_restart(
                delivery_id="d",
                verified=desk.live.first,
                reason_code="engine_missing_after_restart",
                lease_until_ns=time.time_ns() + 10**9,
                runner_restarted=True,
            )
    await desk.new_runner()
    assert desk.restarts() == 0


@pytest.mark.parametrize(
    "changed",
    [
        {"operator": ""},
        {"operator": " "},
        {"operator": "x" * 129},
        {"reason": "two\nlines"},
        {"reason": None},
        {"deployment_instance_id": "not-an-id"},
        {"unknown": "1"},
    ],
)
async def test_arguments_that_do_not_fit_change_nothing(desk: Desk, changed: Any) -> None:
    assert await refused(desk.enter(**changed)) == "arguments_invalid"
    assert (desk.node.calls, desk.in_force()) == ([], None)
    for generation in (True, 0, "1"):
        assert await refused(desk.release(uuid4(), generation=generation)) == "arguments_invalid"


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux abstract sockets")
async def test_daemon_retries_the_signed_hold_after_a_temporary_storage_failure(
    desk: Desk, monkeypatch
) -> None:
    stop = asyncio.Event()
    tasks: list[asyncio.Task] = []
    monkeypatch.setattr(_daemon, "_HOLD_RETRY_SECS", 0.02)
    monkeypatch.setattr(
        _daemon, "_runner_fact_authority", lambda _capability, row: desk.authority(row)
    )
    server = await _daemon._start_local_control(
        state_path=desk.live.database,
        command_runtime=desk.live.coordinator,
        host=desk.node,
        state_store=desk.live.store,
        capability=SimpleNamespace(binding_status="validated"),
        fact_emitter=None,
        position_takeover=None,
        live_admission=SimpleNamespace(restart_refusal=desk.restart_refusal),
        tasks=tasks,
        stop=stop,
    )
    assert server is not None and len(tasks) == 1
    address = control_address(desk.live.database)
    target = {"deployment_instance_id": str(desk.instance), **WHO}
    try:
        with monkeypatch.context() as patch:

            def full(*_args: Any, **_kwargs: Any) -> None:
                raise sqlite3.OperationalError("temporarily full")

            patch.setattr(desk.live.store._outbox, "_enqueue_in_transaction", full)
            with pytest.raises(ControlOutcomeUnknown):
                await asyncio.to_thread(send_command, address, "enter_reduce_only", target)
            assert desk.node.identity is not None and desk.in_force() is None
        # Nothing else is sent to the daemon before the record appears.
        async with asyncio.timeout(3):
            while desk.in_force() is None or desk.in_force() != desk.node.identity:
                await asyncio.sleep(0.01)
        assert desk.node.calls.count(("withdraw", None)) == 1
        assert len(desk.signed()) == 1
        [row] = (await asyncio.to_thread(send_command, address, "show", {}))["deployments"]
        assert row["reduce_only"]["takeover_id"] == str(desk.in_force())
        # A fresh connection to the same database reads the same open hold.
        with sqlite3.connect(desk.live.database) as db:
            db.row_factory = sqlite3.Row
            persisted = reduce_only.current(db, desk.instance)
        assert persisted is not None and persisted.takeover_id == desk.node.identity
    finally:
        stop.set()
        await _daemon._close_local_control(server)
        await asyncio.wait_for(asyncio.gather(*tasks), 3)


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux abstract sockets")
async def test_the_daemon_serves_the_commands(desk: Desk, monkeypatch) -> None:
    tasks: list[asyncio.Task] = []
    stop = asyncio.Event()

    def start(takeover: Any) -> Any:
        return _daemon._start_local_control(
            tasks=tasks,
            stop=stop,
            state_path=desk.live.database,
            command_runtime=desk.live.coordinator,
            host=desk.node,
            state_store=desk.live.store,
            capability=SimpleNamespace(binding_status="validated"),
            fact_emitter=None,
            position_takeover=takeover,
            live_admission=SimpleNamespace(restart_refusal=desk.restart_refusal),
        )

    async def ask(command: str, **arguments: Any) -> Any:
        address = control_address(desk.live.database)
        return await asyncio.to_thread(send_command, address, command, arguments)

    monkeypatch.setattr(
        _daemon, "_runner_fact_authority", lambda _capability, row: desk.authority(row)
    )
    target = {"deployment_instance_id": str(desk.instance), **WHO}
    server = await start(None)
    entered = await ask("enter_reduce_only", **target)
    named = {**target, "generation": 1, "takeover_id": entered["takeover_id"]}

    # Where a position is taken over and nothing can read the account, nothing is released.
    monkeypatch.setattr(_daemon, "takes_a_position_over", lambda _spec, mode: mode == "live")
    with pytest.raises(ControlRefused) as unread:
        await ask("release_reduce_only", **named)
    assert unread.value.code == "positions_differ"
    # A second runner on the same state goes on without the entry, not down.
    assert await start(None) is None
    await _daemon._close_local_control(server)
    await _daemon._close_local_control(None)
    stop.set()
    await asyncio.gather(*tasks)
    stop = asyncio.Event()

    server = await start(SimpleNamespace(differences=desk.takeover_differences))
    try:
        desk.differ = ("position_protection_unconfirmed",)
        with pytest.raises(ControlRefused) as missing:
            await ask("release_reduce_only", **named)
        assert missing.value.code == "position_protection_unconfirmed"
        assert desk.in_force() == desk.node.identity == UUID(named["takeover_id"])
        desk.differ = ()
        assert (await ask("release_reduce_only", **named))["changed"] is True
        assert desk.compared == 2
        monkeypatch.setattr(_daemon, "takes_a_position_over", lambda _spec, _mode: False)
        again = await ask("release_reduce_only", **named)
        assert (again["changed"], desk.compared) == (False, 2)
    finally:
        stop.set()
        await _daemon._close_local_control(server)
        await asyncio.gather(*tasks)
    with pytest.raises(ControlUnavailable):
        await ask("show")


async def test_a_command_that_does_not_end_does_not_keep_the_daemon_from_stopping(
    monkeypatch,
) -> None:
    async def close() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(_daemon, "_CONTROL_CLOSE_SECS", 0.01)
    await asyncio.wait_for(_daemon._close_local_control(SimpleNamespace(close=close)), 1)


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux abstract sockets")
async def test_control_cli_recovers_an_unrecorded_hold_over_the_local_socket(
    desk: Desk, monkeypatch
) -> None:
    # Invoke the arx-runner console entry point from a fresh process.
    async def cli(*argv: str) -> tuple[int, str, str]:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            "-c",
            "from custos.cli.subcommands import main; raise SystemExit(main())",
            "control",
            *argv,
            "--runner-fact-outbox",
            str(desk.live.database),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), 30)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        assert process.returncode is not None
        return process.returncode, stdout.decode(), stderr.decode()

    def disk_full(*_args: Any, **_kwargs: Any) -> None:
        raise sqlite3.OperationalError("disk full")

    server = RunnerControlServer(control_address(desk.live.database), desk.controls.handlers())
    await server.start()
    target = (
        "--deployment-instance-id",
        str(desk.instance),
        "--operator",
        "ops",
        "--reason",
        "hold",
    )
    try:
        with monkeypatch.context() as patch:
            patch.setattr(desk.live.store._outbox, "_enqueue_in_transaction", disk_full)
            code, _, err = await cli("enter-reduce-only", *target)
            assert code == 2 and "control show" in err
        code, out, err = await cli("show")
        assert code == 0
        [row] = json.loads(out)["deployments"]
        assert "reduce_only" in row["new_exposure_refused_by"] and row["reduce_only"] is None
        assert "before restarting" in err
        assert not desk.signed()
        plan = (
            "plan-restart",
            "--cause",
            "host_maintenance",
            "--operator",
            "ops",
            "--reason",
            "maintenance",
        )
        code, _, err = await cli(*plan)
        assert code == 1 and "reduce_only_not_recorded" in err
        assert not desk.signed("planned_restart")
        code, out, err = await cli("enter-reduce-only", *target)
        assert code == 0 and "check open orders at the venue" in err
        identity = json.loads(out)["takeover_id"]
        code, out, err = await cli("show")
        assert code == 0 and "before restarting" not in err
        assert json.loads(out)["deployments"][0]["reduce_only"]["takeover_id"] == identity
        assert UUID(identity) == desk.node.identity == desk.in_force()
        assert [fact["message"] for fact in desk.signed()] == ["reduce_only_entered"]
        code, out, _ = await cli(*plan)
        assert code == 0 and json.loads(out)["deployments"][0]["left"] == 2
    finally:
        await server.close()
