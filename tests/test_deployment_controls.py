"""What the local commands change, against the real store, lifecycle and coordinator.

The node's side is a host that records what it is told; that a boundary refuses entries and
passes closes is tested with the boundary.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from custos.cli import _daemon
from custos.core import reduce_only
from custos.core.deployment_controls import DeploymentControls
from custos.core.runner_control import (
    ControlRefused,
    ControlUnavailable,
    control_address,
    send_command,
)
from custos.core.runtime_log_fact import RunnerRuntimeLogEmitter, RuntimeLogRedactor
from tests.test_live_admission_runtime import Live
from tests.test_live_takeover import authority, live  # noqa: F401 - fixtures

WHO = {"operator": "night-shift", "reason": "looked at the venue"}


class Node:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.taking_over = False
        self.identity: UUID | None = None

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
        )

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

    def signed(self) -> list[dict[str, Any]]:
        with sqlite3.connect(self.live.database) as connection:
            rows = connection.execute(
                "SELECT payload FROM runner_fact_outbox ORDER BY source_seq_start"
            ).fetchall()
        facts = [fact for row in rows for fact in json.loads(bytes(row[0]))["facts"]]
        return [fact for fact in facts if str(fact.get("message", "")).startswith("reduce_only")]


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

    monkeypatch.setattr(desk.live.store._outbox, "_enqueue_in_transaction", full)
    with pytest.raises(sqlite3.OperationalError):
        await desk.release(identity)
    assert (desk.in_force(), desk.node.identity) == (identity, identity)
    monkeypatch.undo()
    await desk.release(identity)

    monkeypatch.setattr(desk.live.store._outbox, "_enqueue_in_transaction", full)
    with pytest.raises(sqlite3.OperationalError):
        await desk.enter()
    # Not on the record, and all the same nothing may add to the position here.
    assert desk.in_force() is None
    assert desk.node.identity is not None


async def test_a_request_is_recorded_and_withdraws_what_could_still_add(desk: Desk) -> None:
    answer = await desk.enter()
    identity = UUID(answer["takeover_id"])
    assert answer == {
        "takeover_id": str(identity),
        "changed": True,
        "orders_that_could_still_add": 1,
    }
    assert (desk.in_force(), desk.node.identity) == (identity, identity)
    assert [call[0] for call in desk.node.calls] == ["enter", "enter", "withdraw"]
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
    }
    assert await desk.controls.show({}) == {"deployments": [row]}
    identity = desk.take_over()
    (shown,) = (await desk.controls.show({}))["deployments"]
    assert shown["reduce_only"] == {"takeover_id": str(identity), "cause": "takeover"}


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
async def test_the_daemon_serves_the_commands(desk: Desk, monkeypatch) -> None:
    def start(takeover: Any) -> Any:
        return _daemon._start_local_control(
            state_path=desk.live.database,
            command_runtime=desk.live.coordinator,
            host=desk.node,
            state_store=desk.live.store,
            capability=SimpleNamespace(binding_status="validated"),
            fact_emitter=None,
            position_takeover=takeover,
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

    server = await start(SimpleNamespace(differences=desk.takeover_differences))
    try:
        assert (await ask("release_reduce_only", **named))["changed"] is True
        assert desk.compared == 1
        monkeypatch.setattr(_daemon, "takes_a_position_over", lambda _spec, _mode: False)
        again = await ask("release_reduce_only", **named)
        assert (again["changed"], desk.compared) == (False, 1)
    finally:
        await _daemon._close_local_control(server)
    with pytest.raises(ControlUnavailable):
        await ask("show")


async def test_a_command_that_does_not_end_does_not_keep_the_daemon_from_stopping(
    monkeypatch,
) -> None:
    async def close() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(_daemon, "_CONTROL_CLOSE_SECS", 0.01)
    await asyncio.wait_for(_daemon._close_local_control(SimpleNamespace(close=close)), 1)
