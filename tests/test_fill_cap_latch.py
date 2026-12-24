"""A fill over a cap stops new exposure until the books are back within it, and no longer."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from custos.cli._daemon import _run_fill_cap_reports
from custos.core.runner_fact import (
    RunnerFactEmitter,
    RunnerFactIdentity,
    RunnerPostTradeRiskBreach,
    RunnerStateAuthorityError,
)
from custos.core.runner_fill_cap_report import RunnerFillCapReporter
from custos.core.runtime_log_fact import RunnerRuntimeLogEmitter, RuntimeLogRedactor
from tests.test_runner_policy_revisions import INSTANCE, _deploy, _policy
from tests.test_runner_policy_runtime import POLICY_IDS, TENANT_ID, _store
from tests.test_runner_runtime_log_fact_identity import _authority

SECOND = 1_000_000_000
FIRST = replace(_authority(), tenant_id=TENANT_ID)
OTHER = replace(FIRST, deployment_instance_id=UUID("20000000-0000-4000-8000-000000000009"))
TESTNET = replace(
    FIRST,
    trading_mode="testnet",
    deployment_instance_id=UUID("20000000-0000-4000-8000-000000000008"),
)


class Runner:
    """A store under a signed policy (100 an order, 500 in all) and what it reports."""

    def __init__(self, database: Path) -> None:
        self.database = database
        self.running = [FIRST]
        self.policy = 1
        self.events = 0
        self.restart()

    def restart(self) -> None:
        self.store = _store(self.database)
        self.emitter = RunnerFactEmitter(
            self.store._outbox,
            RunnerFactIdentity(Ed25519PrivateKey.generate(), "fill-cap-test"),
            lambda: None,
        )
        self.reporter = RunnerFillCapReporter(
            deployments=lambda: [SimpleNamespace(authority=row) for row in self.running],
            logs=RunnerRuntimeLogEmitter(
                emitter=self.emitter,
                capability=SimpleNamespace(binding_status="validated"),
                redactor=RuntimeLogRedactor(),
            ),
            latches=self.store,
        )

    def _event(self) -> dict:
        self.events += 1
        return {"event_id": f"event-{self.events}", "deployment_instance_id": INSTANCE}

    def reserve(self, order: str, notional: str = "10") -> None:
        self.store.reserve_order_notional_sync(
            **self._event(),
            client_order_id=order,
            policy_id=POLICY_IDS[self.policy],
            requested_notional=Decimal(notional),
        )

    def fill(self, order: str, notional: str, **fields) -> None:
        self.store.record_order_fill_sync(
            **self._event(),
            client_order_id=order,
            fill_notional=Decimal(notional),
            fill_quantity=fields.pop("quantity", Decimal(10)),
            leaves_quantity=Decimal(0),
            **fields,
        )

    def open(self, order: str, notional: str, reserved: str = "100", **fields) -> None:
        self.reserve(order, reserved)
        self.fill(order, notional, **fields)

    def over(self, order: str, notional: str, reserved: str = "100", **fields) -> None:
        with pytest.raises(RunnerPostTradeRiskBreach):
            self.open(order, notional, reserved, **fields)

    def close(self, order: str, quantity: str = "10") -> None:
        self.store.record_position_reduction_sync(
            **self._event(),
            client_order_id=order,
            reduction_notional=Decimal(1),
            reduction_quantity=Decimal(quantity),
        )

    def refuses(self) -> str | None:
        """Why the next order that adds exposure is refused, or None where it is let out."""
        order = f"probe-{self.events}"
        try:
            self.reserve(order, "0.001")
        except RunnerStateAuthorityError as refusal:
            return str(refusal).rpartition(": ")[2]
        self.store.release_order_reservation_sync(
            **self._event(), client_order_id=order, reason="canceled"
        )
        return None

    async def adopt(self, revision: int, **changes) -> None:
        await self.store.record_verified_runner_safety_policy(_policy(revision, **changes))
        self.policy = revision

    def latch(self) -> dict:
        with sqlite3.connect(self.database) as connection:
            connection.row_factory = sqlite3.Row
            return dict(connection.execute("SELECT * FROM runner_risk_latch").fetchone())

    def move_latch(self, **columns: int) -> None:
        with sqlite3.connect(self.database) as connection:
            for name, value in columns.items():
                connection.execute(f"UPDATE runner_risk_latch SET {name} = ?", (value,))

    def facts(self) -> list[tuple[str, dict]]:
        with sqlite3.connect(self.database) as connection:
            rows = connection.execute("SELECT payload FROM runner_fact_outbox ORDER BY rowid")
            batches = [json.loads(row[0]) for row in rows]
        return [
            (batch["deployment_instance_id"], fact) for batch in batches for fact in batch["facts"]
        ]

    async def hears(self) -> list[dict]:
        """What one more read reports."""
        before = len(self.facts())
        await self.reporter.observe()
        return [
            {"message": fact["message"], "level": fact["level"], **fact["structured_fields"]}
            for _, fact in self.facts()[before:]
        ]


@pytest.fixture
async def runner(tmp_path: Path) -> Runner:
    database = tmp_path / "runner-state.sqlite3"
    opened = Runner(database)
    _deploy(database)
    await opened.adopt(1)
    return opened


ORDER = "per-order_fill_cap_exceeded"
TOTAL = "aggregate_fill_cap_exceeded"


async def test_a_fill_over_the_order_cap_holds_until_its_position_is_back_within_it(runner):
    runner.over("late", "100.01")
    assert runner.refuses() == ORDER
    runner.restart()
    assert runner.refuses() == ORDER

    # 0.0005 of 10 is what brings 100.01 to 100.005; a little more is within the cap.
    runner.close("late", "0.0005")
    assert runner.refuses() == ORDER
    runner.close("late", "0.0005")
    assert runner.refuses() is None
    assert runner.latch()["cleared_at_ns"] is not None


async def test_closing_the_position_lifts_the_hold_after_a_restart_too(runner):
    runner.over("late", "120")
    runner.close("late")
    runner.restart()
    assert runner.refuses() is None


async def test_the_books_stay_as_they_were(runner):
    runner.open("other", "40", "50")
    runner.over("late", "120")
    runner.close("late", "5")
    assert runner.refuses() is None
    held = {
        order: runner.store.load_order_reservation_sync(INSTANCE, order).filled_exposure
        for order in ("other", "late")
    }
    assert held == {"other": Decimal("40"), "late": Decimal("60")}


async def test_a_reversing_fill_closes_what_was_over(runner):
    side = {"position_id": "position", "instrument_id": "BTCUSDT"}
    runner.reserve("back", "100")
    runner.over("late", "120", side="BUY", **side)
    assert runner.refuses() == ORDER
    runner.fill("back", "60", quantity=Decimal(5), side="SELL", **side)
    assert runner.refuses() is None


async def test_another_order_within_the_cap_neither_holds_nor_lifts(runner):
    runner.open("other", "100")
    runner.over("late", "120")
    runner.close("other")
    assert runner.refuses() == ORDER
    runner.close("late")
    assert runner.refuses() is None


async def test_two_orders_over_the_cap_must_both_come_back(runner):
    runner.reserve("second", "100")
    runner.over("first", "120")
    with pytest.raises(RunnerPostTradeRiskBreach):
        runner.fill("second", "130")
    runner.close("first")
    assert runner.refuses() == ORDER
    runner.close("second")
    assert runner.refuses() is None


def _nearly_full(runner: Runner) -> None:
    for number in range(4):
        runner.open(f"order-{number}", "100")
    runner.open("order-4", "50", "50")


async def test_a_total_over_its_cap_holds_until_it_is_back(runner):
    _nearly_full(runner)
    runner.over("late", "50.01", "50")
    assert runner.latch()["reason_code"] == TOTAL
    assert runner.refuses() == TOTAL
    runner.close("order-0", "0.0005")
    assert runner.refuses() == TOTAL
    # Any position brings the total back, not only the one that took it over.
    runner.close("order-0", "0.01")
    assert runner.refuses() is None


async def test_cancelling_a_waiting_order_brings_the_total_back(runner):
    for number in range(4):
        runner.open(f"order-{number}", "100")
    runner.reserve("waiting", "50")
    runner.over("late", "50.01", "50")
    assert runner.refuses() == TOTAL
    runner.store.release_order_reservation_sync(
        **runner._event(), client_order_id="waiting", reason="canceled"
    )
    assert runner.refuses() is None


async def test_one_fill_over_both_caps_is_two_holds(runner):
    _nearly_full(runner)
    runner.close("order-4")
    runner.over("late", "120")
    assert runner.refuses() == f"{TOTAL}+{ORDER}"
    runner.close("order-0")
    assert runner.refuses() == ORDER
    runner.close("late")
    assert runner.refuses() is None


@pytest.mark.parametrize("cap", ["order", "total"])
async def test_a_policy_with_a_higher_cap_lifts_the_hold(runner, cap):
    if cap == "order":
        runner.over("late", "100.01")
        await runner.adopt(2, max_order="101", max_total="500")
    else:
        _nearly_full(runner)
        runner.over("late", "50.01", "50")
        await runner.adopt(2, max_total="501")
    assert runner.refuses() is None


async def test_a_policy_that_leaves_the_cap_does_not(runner):
    runner.over("late", "100.01")
    await runner.adopt(2)
    assert runner.refuses() == ORDER


@pytest.mark.parametrize("conflict_first", [True, False])
@pytest.mark.parametrize("policy_first", [True, False])
async def test_a_policy_conflict_and_a_fill_over_a_cap_lift_apart(
    runner, conflict_first, policy_first
):
    async def conflict():
        await runner.store.record_verified_runner_safety_policy(_policy(1, max_total="501"))

    runner.reserve("late", "100")
    if conflict_first:
        await conflict()
    with pytest.raises(RunnerPostTradeRiskBreach):
        runner.fill("late", "120")
    if not conflict_first:
        await conflict()

    if policy_first:
        await runner.adopt(2)
        assert runner.refuses() == ORDER
        runner.close("late")
    else:
        runner.close("late")
        assert runner.refuses() == "runner_policy_conflict"
        await runner.adopt(2)
    assert runner.refuses() is None


async def test_a_latch_an_earlier_release_left_lifts_by_itself(runner):
    """It cleared none, whatever became of the position."""
    runner.over("late", "120")
    runner.close("late")
    assert runner.latch()["reason_code"] == ORDER
    assert runner.latch()["cleared_at_ns"] is None
    runner.restart()
    assert await runner.hears() == []
    assert runner.latch()["cleared_at_ns"] is not None


async def test_the_same_fill_again_latches_nothing(runner):
    runner.reserve("late", "100")
    fill = {**runner._event(), "client_order_id": "late", "fill_quantity": Decimal(10)}
    with pytest.raises(RunnerPostTradeRiskBreach):
        runner.store.record_order_fill_sync(**fill, fill_notional=Decimal(120))
    runner.close("late")
    assert runner.refuses() is None
    runner.store.record_order_fill_sync(**fill, fill_notional=Decimal(120))
    assert runner.refuses() is None


# What the control plane hears.


async def test_the_start_and_the_end_are_each_reported_once(runner):
    assert await runner.hears() == []
    runner.over("late", "100.01")
    [held] = await runner.hears()
    hold = held.pop("hold_id")
    assert held == {
        "message": "new_exposure_held",
        "level": "WARN",
        "reason": "order_fill_over_cap",
        "at_start": False,
        "notional": "100.01",
        "limit": "100",
    }
    assert await runner.hears() == []

    runner.close("late")
    [resumed] = await runner.hears()
    assert resumed.pop("detail") == "0"
    assert resumed == {
        "message": "new_exposure_resumed",
        "level": "INFO",
        "reason": "order_fill_over_cap",
        "hold_id": hold,
    }
    assert await runner.hears() == []
    assert runner.refuses() is None

    runner.over("again", "101")
    [second] = await runner.hears()
    assert second["message"] == "new_exposure_held"
    assert second["hold_id"] != hold


async def test_the_end_says_for_how_many_seconds(runner):
    runner.over("late", "120")
    runner.move_latch(latched_at_ns=runner.latch()["latched_at_ns"] - 90 * SECOND)
    [held] = await runner.hears()
    assert held["at_start"] is True
    runner.close("late")
    [resumed] = await runner.hears()
    assert resumed["detail"] == "90"


async def test_a_hold_between_two_reads_is_reported_as_both(runner):
    await runner.hears()
    runner.over("late", "120")
    runner.close("late")
    assert runner.refuses() is None
    held, resumed = await runner.hears()
    assert [held["message"], resumed["message"]] == ["new_exposure_held", "new_exposure_resumed"]
    assert held["hold_id"] == resumed["hold_id"]
    assert await runner.hears() == []


async def test_a_hold_that_ended_and_began_again_between_two_reads_is_two(runner):
    await runner.hears()
    runner.over("late", "120")
    [first] = await runner.hears()
    runner.close("late")
    assert runner.refuses() is None
    runner.over("again", "130")
    resumed, second = await runner.hears()
    assert (resumed["message"], resumed["hold_id"]) == ("new_exposure_resumed", first["hold_id"])
    assert (second["message"], second["notional"]) == ("new_exposure_held", "130")
    assert second["hold_id"] != first["hold_id"]


async def test_after_a_restart_a_standing_hold_is_reported_again(runner):
    runner.over("late", "120")
    [before] = await runner.hears()
    runner.restart()
    [after] = await runner.hears()
    assert after["at_start"] is True
    assert after["hold_id"] != before["hold_id"]


async def test_each_reason_has_its_own_hold(runner):
    await runner.hears()
    _nearly_full(runner)
    runner.close("order-4")
    runner.over("late", "120")
    held = {row["reason"]: row for row in await runner.hears()}
    assert held["notional_exceeded"]["notional"] == "520"
    assert held["notional_exceeded"]["limit"] == "500"
    assert held["order_fill_over_cap"]["notional"] == "120"
    runner.close("order-0")
    [resumed] = await runner.hears()
    assert resumed["reason"] == "notional_exceeded"
    assert resumed["hold_id"] == held["notional_exceeded"]["hold_id"]
    runner.close("late")
    [resumed] = await runner.hears()
    assert resumed["hold_id"] == held["order_fill_over_cap"]["hold_id"]


async def test_every_deployment_of_the_mode_reports_and_no_other(runner):
    runner.running = [FIRST, OTHER, TESTNET]
    runner.over("late", "120")
    held = await runner.hears()
    assert [name for name, _ in runner.facts()] != []
    assert {name for name, _ in runner.facts()} == {
        str(FIRST.deployment_instance_id),
        str(OTHER.deployment_instance_id),
    }
    assert len({row["hold_id"] for row in held}) == 2


async def test_a_deployment_that_stops_says_nothing_and_a_later_one_starts_anew(runner):
    runner.over("late", "120")
    await runner.hears()
    runner.running = []
    assert await runner.hears() == []
    runner.running = [OTHER]
    [held] = await runner.hears()
    assert (held["message"], held["at_start"]) == ("new_exposure_held", True)


async def test_a_policy_conflict_is_not_reported_here(runner):
    await runner.store.record_verified_runner_safety_policy(_policy(1, max_total="501"))
    assert await runner.hears() == []
    assert runner.latch()["cleared_at_ns"] is None


async def test_a_second_reason_does_not_borrow_the_time_of_the_first(runner):
    runner.reserve("late", "100")
    await runner.store.record_verified_runner_safety_policy(_policy(1, max_total="501"))
    runner.move_latch(latched_at_ns=runner.latch()["latched_at_ns"] - 90 * SECOND)
    await runner.hears()
    with pytest.raises(RunnerPostTradeRiskBreach):
        runner.fill("late", "120")
    [held] = await runner.hears()
    assert held["at_start"] is False
    runner.close("late")
    [resumed] = await runner.hears()
    assert resumed["detail"] == "0"


async def test_a_report_that_fails_is_tried_again_and_lifts_all_the_same(runner, monkeypatch):
    await runner.hears()
    runner.over("late", "120")

    async def broken(*_args, **_kwargs):
        raise OSError("no space")

    with monkeypatch.context() as patch:
        patch.setattr(runner.reporter._logs, "emit", broken)
        assert await runner.hears() == []
    [held] = await runner.hears()
    assert (held["message"], held["at_start"]) == ("new_exposure_held", False)

    runner.close("late")
    with monkeypatch.context() as patch:
        patch.setattr(runner.reporter._logs, "emit", broken)
        assert await runner.hears() == []
    assert runner.latch()["cleared_at_ns"] is not None
    [resumed] = await runner.hears()
    assert resumed["hold_id"] == held["hold_id"]


async def test_a_first_report_that_fails_is_still_the_first(runner, monkeypatch):
    runner.over("late", "120")

    async def broken(*_args, **_kwargs):
        raise OSError("no space")

    with monkeypatch.context() as patch:
        patch.setattr(runner.reporter._logs, "emit", broken)
        assert await runner.hears() == []
    [held] = await runner.hears()
    assert held["at_start"] is True


async def test_another_fill_over_the_cap_joins_the_standing_hold(runner):
    await runner.hears()
    runner.reserve("second", "100")
    runner.over("first", "120")
    assert len(await runner.hears()) == 1
    since = runner.latch()["latched_at_ns"]
    with pytest.raises(RunnerPostTradeRiskBreach):
        runner.fill("second", "130")
    assert runner.latch()["latched_at_ns"] == since
    assert await runner.hears() == []


async def test_a_hold_that_began_while_it_was_read_ends_once(runner):
    await runner.hears()
    runner.over("late", "120")
    runner.move_latch(latched_at_ns=runner.latch()["latched_at_ns"] + 60 * SECOND)
    assert len(await runner.hears()) == 1
    runner.close("late")
    assert len(await runner.hears()) == 1
    assert await runner.hears() == []


async def test_a_latch_that_cannot_be_read_does_not_stop_the_reports(runner, monkeypatch):
    runner.over("late", "120")

    async def broken(_mode):
        raise OSError("locked")

    with monkeypatch.context() as patch:
        patch.setattr(runner.store, "settle_fill_cap_latch", broken)
        assert await runner.hears() == []
    assert len(await runner.hears()) == 1


async def test_the_daemon_lifts_and_reports_until_it_stops(runner):
    runner.over("late", "120")
    stop = asyncio.Event()
    task = asyncio.create_task(
        _run_fill_cap_reports(stop, reporter=runner.reporter, interval_secs=0.01)
    )
    while not runner.facts():
        await asyncio.sleep(0.01)
    runner.close("late")
    while len(runner.facts()) < 2:
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, timeout=5)
    assert runner.latch()["cleared_at_ns"] is not None
