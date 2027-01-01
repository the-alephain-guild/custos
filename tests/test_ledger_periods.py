"""Ledger periods over a stop, over a boundary nobody read, and ended early.

The outbox and the kept state are the real ones; the venue is a host that records what it
is asked for.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from custos.core import runner_fact_producer as producer
from custos.core.ledger_progress import (
    BalanceTrail,
    WalletReading,
    WalletTrail,
    advance_wallet_trail,
)
from custos.core.runner_fact import (
    RunnerFactEmitter,
    RunnerFactIdentity,
    RunnerFactOutbox,
    RunnerStateStore,
)
from custos.core.runner_fact_producer import RunnerFactProductionLoop, VenueLedgerEvidence
from custos.core.wallet_watch import (
    LateRow,
    UnexplainedRow,
    WalletObservation,
    WalletReadRefused,
    WalletReports,
)
from tests.test_strategy_signal_bridge import _deployment

DAY = timedelta(days=1)
MIDNIGHT = datetime(2026, 10, 12, tzinfo=UTC)
COMPLETE = dict.fromkeys(
    (
        "balances_complete",
        "positions_complete",
        "fills_complete",
        "fees_complete",
        "cash_flows_complete",
    ),
    True,
)


def trail(balance: str, asked: int, *, since: int = 1, account: str = "42") -> WalletTrail:
    reading = WalletReading(Decimal(balance), asked, asked + 1)
    return WalletTrail(account, BalanceTrail(since, {"USDT": reading}))


class Runner:
    """One runner's state. ``run`` starts a process on it and lets the clock pass ``ticks``."""

    def __init__(self, path, monkeypatch) -> None:
        self.outbox = RunnerFactOutbox(path)
        self.key = Ed25519PrivateKey.generate()
        self.monkeypatch = monkeypatch
        self.deployment = _deployment()
        self.instance = self.deployment.authority.deployment_instance_id
        self.asked: list[tuple[datetime, datetime]] = []
        self.answer: dict = {}
        self.fails = False
        self.wallet: list = []
        self.reports: list[dict] = []
        store = SimpleNamespace(_outbox=self.outbox)
        self.progress = SimpleNamespace(
            load_reported_through=partial(RunnerStateStore.load_reported_through, store),
            pending_wallet_closes=partial(RunnerStateStore.pending_wallet_closes, store),
            advance_wallet_trail_sync=partial(RunnerStateStore.advance_wallet_trail_sync, store),
        )
        self.kept = partial(RunnerStateStore.load_wallet_trail_sync, store, self.instance)

    def runner_fact_deployments(self):
        return (self.deployment,)

    async def runner_fact_venue_ledger(self, _instance, coverage_from, closed_at):
        self.asked.append((coverage_from, closed_at))
        if self.fails:
            raise RuntimeError("the venue does not answer")
        return replace(
            VenueLedgerEvidence(
                venue="BINANCE",
                source="venue_api",
                watermark="w",
                coverage_from=coverage_from,
                observed_through=closed_at,
                completeness=COMPLETE,
                balances=(),
                positions=(),
                fills=(),
                fees=(),
            ),
            **self.answer,
        )

    async def runner_fact_wallet(self, _instance):
        seen = self.wallet.pop(0)
        if isinstance(seen, Exception):
            raise seen
        return seen

    def sign_runner_report(self, instance, **report):
        assert instance == self.deployment.deployment_instance_id
        self.reports.append(report)

    def process(self, *, progress=True) -> RunnerFactProductionLoop:
        return RunnerFactProductionLoop(
            host=self,  # type: ignore[arg-type]
            emitter=RunnerFactEmitter(
                self.outbox, RunnerFactIdentity(self.key, "periods"), lambda: None
            ),
            snapshot_interval_secs=1,
            period_secs=86_400,
            period_retry_secs=1,
            progress=self.progress if progress else None,
        )

    def run(self, *ticks, loop=None, watch=False):
        """Each tick is the time of one round, or something to do before the next one."""
        loop = loop or self.process()
        clock = [MIDNIGHT]

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock[0]

        remaining = list(ticks)

        async def advance(stop, _seconds=None):
            while remaining:
                step = remaining.pop(0)
                if not callable(step):
                    clock[0] = step
                    return
                step(loop)
            stop.set()

        async def go() -> None:
            stop = asyncio.Event()
            await advance(stop)
            if not stop.is_set():
                await (loop.run_wallet_watch if watch else loop.run_periods)(stop)

        self.monkeypatch.setattr(loop, "_wait", advance)
        self.monkeypatch.setattr(producer, "datetime", Clock)
        asyncio.run(go())
        return loop

    def facts(self) -> list[dict]:
        pending = asyncio.run(self.outbox.pending(limit=100))
        return [fact for batch in pending for fact in json.loads(batch.payload)["facts"]]

    def periods(self) -> list[tuple[str, str]]:
        return [
            (fact["period_started_at"], fact["closed_at"])
            for fact in self.facts()
            if fact["kind"] == "reconciliation_period_closed"
        ]


@pytest.fixture
def runner(tmp_path, monkeypatch) -> Runner:
    return Runner(tmp_path / "state.sqlite3", monkeypatch)


def day(number: int, hour: int = 0, minute: int = 0, second: int = 0) -> datetime:
    return MIDNIGHT + timedelta(days=number, hours=hour, minutes=minute, seconds=second)


def named(*moments: datetime) -> list[tuple[str, str]]:
    names = [f"{moment:%Y-%m-%dT%H:%M:%SZ}" for moment in moments]
    return list(zip(names, names[1:], strict=False))


def test_a_restart_goes_on_where_the_last_run_stopped(runner) -> None:
    """The process stopped on day 1 and is back on day 2: day 1 is not left out."""
    runner.run(day(0, 10), day(1, 0, 1))
    runner.run(day(2, 2), day(2, 3))
    assert runner.periods() == named(day(0), day(1), day(2))
    assert runner.asked == [(day(0), day(1)), (day(1), day(2))]


def test_without_kept_state_a_restart_still_starts_at_the_day_it_is_in(runner) -> None:
    runner.run(day(0, 10), day(1, 0, 1), loop=runner.process(progress=False))
    runner.run(day(2, 2), day(3, 0, 1), loop=runner.process(progress=False))
    assert runner.asked == [(day(0), day(1)), (day(2), day(3))]


def test_boundaries_nobody_read_become_one_longer_period(runner) -> None:
    runner.run(day(0, 10), day(1, 0, 1))
    runner.run(day(5, 7), day(6, 0, 1))
    assert runner.periods() == named(day(0), day(1), day(5), day(6))


def test_a_venue_that_does_not_answer_is_made_up_for(runner) -> None:
    def down(_loop):
        runner.fails = True

    def back(_loop):
        runner.fails = False

    runner.run(
        day(0, 10), day(1, 0, 1), down, day(2, 0, 1), day(3, 0, 1), day(4, 0, 2), back, day(4, 5)
    )
    assert runner.periods() == named(day(0), day(1), day(4))


def test_a_longer_period_ends_with_its_month_and_the_month_is_closed(runner) -> None:
    october, november = datetime(2026, 10, 30, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC)
    runner.run(october - timedelta(hours=1), october + timedelta(minutes=1))
    late = november + timedelta(days=3, hours=4)
    runner.run(late, late + timedelta(seconds=1), late + timedelta(seconds=2))
    assert runner.periods() == named(october - DAY, october, november, november + timedelta(days=3))
    months = [fact for fact in runner.facts() if fact["kind"] == "period_closed"]
    assert [(fact["period"], fact["closed_at"]) for fact in months] == [
        ("2026-10", "2026-11-01T00:00:00Z")
    ]


def test_a_span_the_venue_no_longer_answers_for_is_a_gap_as_before(runner) -> None:
    runner.run(day(0, 10), day(1, 0, 1))
    runner.run(day(87, 1), day(88, 0, 1))
    assert runner.asked[1:] == [(day(87), day(88))]


def test_a_span_just_inside_what_the_venue_answers_for_is_not_a_gap(runner) -> None:
    runner.run(day(0, 10), day(1, 0, 1))
    runner.run(day(85, 1), day(85, 2))
    assert runner.asked[1] == (day(1), datetime(2026, 11, 1, tzinfo=UTC))


def test_another_generation_starts_its_own_periods(runner) -> None:
    runner.run(day(0, 10), day(1, 0, 1))
    authority = replace(runner.deployment.authority, generation=2)
    runner.deployment = replace(runner.deployment, authority=authority)
    runner.run(day(3, 5), day(4, 0, 1))
    assert runner.asked[1:] == [(day(3), day(4))]


def test_a_period_that_was_not_stored_is_not_counted_as_reported(runner, monkeypatch) -> None:
    """The end of the period and the period itself are written together or not at all."""
    before = producer.record_reported_through

    def broken(*arguments):
        before(*arguments)
        raise RuntimeError("the disk is full")

    monkeypatch.setattr(producer, "record_reported_through", broken)
    runner.run(day(0, 10), day(1, 0, 1))
    assert runner.facts() == []
    monkeypatch.setattr(producer, "record_reported_through", before)
    runner.run(day(1, 2), day(1, 3))
    # Nothing was kept, so this run starts at its own day, as a first run does.
    assert runner.periods() == []


def test_unreadable_state_reports_nothing_rather_than_a_guess(runner) -> None:
    runner.run(day(0, 10), day(1, 0, 1))
    reads = [RuntimeError("locked")]
    load = runner.progress.load_reported_through

    async def once_locked(*arguments):
        if reads:
            raise reads.pop()
        return await load(*arguments)

    runner.progress.load_reported_through = once_locked
    runner.run(day(2, 2), day(2, 3), day(2, 4))
    assert runner.periods() == named(day(0), day(1), day(2))


# ---- ended early ---------------------------------------------------------------------


def close_now(runner):
    return lambda loop: loop.request_period_close(runner.deployment.deployment_instance_id)


def test_an_early_close_leaves_the_boundary_where_it_was(runner) -> None:
    moment = day(0, 15, 30, 12) + timedelta(milliseconds=250)
    runner.run(moment, close_now(runner), day(0, 16), day(0, 17), day(1, 0, 0, 5))
    assert runner.periods() == named(day(0), day(0, 15, 30, 12), day(1))


def test_an_early_close_waits_two_minutes_for_what_is_posted_late(runner) -> None:
    ask = close_now(runner)
    runner.run(day(0, 10), ask, day(0, 10, 1, 59))
    assert runner.asked == []
    runner.run(day(0, 10), ask, day(0, 10, 2))
    assert runner.asked == [(day(0), day(0, 10))]


def test_what_is_asked_for_in_the_meantime_moves_the_end_on(runner) -> None:
    ask = close_now(runner)
    runner.run(day(0, 10), ask, day(0, 10, 1), ask, day(0, 10, 2), day(0, 10, 3), day(0, 10, 9))
    assert runner.asked == [(day(0), day(0, 10, 1))]


def test_what_is_asked_for_while_a_period_is_read_ends_the_next_one(runner) -> None:
    ask = close_now(runner)
    read = runner.runner_fact_venue_ledger

    async def read_and_ask(instance, coverage_from, closed_at):
        if not runner.asked:
            ask(loop)
        return await read(instance, coverage_from, closed_at)

    runner.runner_fact_venue_ledger = read_and_ask
    loop = runner.process()
    runner.run(day(0, 10), ask, day(0, 10, 2), day(0, 10, 5), day(0, 10, 9), loop=loop)
    assert runner.periods() == named(day(0), day(0, 10), day(0, 10, 2))


def test_an_early_close_in_the_first_second_of_a_period_ends_nothing(runner) -> None:
    midnight = day(0) + timedelta(milliseconds=300)
    runner.run(midnight, close_now(runner), day(0, 0, 3), day(0, 1))
    assert runner.asked == []


def test_the_boundary_makes_an_early_close_needless(runner) -> None:
    runner.run(day(0, 23, 59), close_now(runner), day(1, 0, 0, 1), day(1, 0, 3), day(1, 1))
    assert runner.asked == [(day(0), day(1))]


def test_an_early_close_survives_a_restart(runner) -> None:
    runner.run(day(0, 15), close_now(runner), day(0, 15, 2))
    runner.run(day(0, 18), day(1, 0, 1))
    assert runner.periods() == named(day(0), day(0, 15), day(1))


def test_two_asks_in_one_second_end_one_period(runner) -> None:
    ask, moment = close_now(runner), day(0, 15)
    again = moment + timedelta(milliseconds=500)
    runner.run(moment, ask, again, ask, day(0, 15, 2, 1), day(0, 15, 9))
    assert runner.asked == [(day(0), moment)]


def test_an_early_close_waits_for_a_late_row_until_the_boundary(runner) -> None:
    late = {
        "cash_flows_may_settle": True,
        "completeness": {**COMPLETE, "cash_flows_complete": False},
    }

    def answer(value):
        return lambda _loop: setattr(runner, "answer", value)

    runner.run(
        day(0, 10),
        close_now(runner),
        answer(late),
        day(0, 11),
        day(0, 23),
        answer({}),
        day(0, 23, 1),
    )
    assert runner.asked == [(day(0), day(0, 10))] * 3
    assert runner.periods() == named(day(0), day(0, 10))


@pytest.mark.parametrize(("minutes", "reported"), [(59, False), (60, True)])
def test_an_early_close_waits_as_long_as_the_boundary_does(runner, minutes, reported) -> None:
    completeness = {**COMPLETE, "cash_flows_complete": False}
    runner.answer = {"cash_flows_may_settle": True, "completeness": completeness}
    loop = runner.process()
    runner.run(day(0, 10), close_now(runner), day(0, 23, 59), loop=loop)
    # From here on the whole day is asked for.
    runner.run(day(1, 0, minutes), loop=loop)
    assert runner.asked == [(day(0), day(0, 10)), (day(0), day(1))]
    assert len(runner.periods()) == reported


@pytest.mark.parametrize(("minutes", "reported"), [(59, False), (60, True)])
def test_a_boundary_waits_an_hour_for_a_late_row_and_no_longer(runner, minutes, reported) -> None:
    completeness = {**COMPLETE, "cash_flows_complete": False}
    runner.answer = {"cash_flows_may_settle": True, "completeness": completeness}
    runner.run(day(0, 10), day(1, 0, minutes))
    assert len(runner.periods()) == reported


def test_a_longer_period_waits_for_a_late_row_too(runner) -> None:
    runner.run(day(0, 10), day(1, 0, 1))
    completeness = {**COMPLETE, "cash_flows_complete": False}
    runner.answer = {"cash_flows_may_settle": True, "completeness": completeness}
    loop = runner.process()
    runner.run(day(5, 0, 30), loop=loop)
    assert runner.periods() == named(day(0), day(1))
    runner.run(day(5, 1), loop=loop)
    assert runner.periods() == named(day(0), day(1), day(5))


def test_flows_that_waiting_does_not_complete_are_reported_at_once(runner) -> None:
    runner.answer = {"completeness": {**COMPLETE, "cash_flows_complete": False}}
    runner.run(day(0, 10), day(1, 0, 0, 1))
    assert runner.periods() == named(day(0), day(1))


# ---- the balance ---------------------------------------------------------------------


def test_the_balance_is_kept_with_the_period_and_for_its_account_only(runner) -> None:
    runner.answer = {"wallet_trail": trail("10.50", 500)}
    runner.run(day(0, 10), day(1, 0, 1))
    assert runner.kept("42") == trail("10.50", 500)
    assert runner.kept("43") is None


def test_an_older_reading_does_not_move_the_balance_back(runner) -> None:
    def advance(wallet):
        return runner.progress.advance_wallet_trail_sync(runner.instance, wallet)

    assert advance(trail("1", 500))
    assert advance(trail("2", 600))
    assert not advance(trail("3", 550))
    assert not advance(trail("3", 600))
    assert runner.kept("42") == trail("2", 600)
    reading = WalletReading(
        Decimal("2"), 700, 701, frozenset({("FUNDING_FEE", 9), ("COMMISSION", 9)})
    )
    assert advance(WalletTrail("42", BalanceTrail(1, {"USDT": reading})))
    assert runner.kept("42").trail.readings == {"USDT": reading}
    # Another account's balance has nothing to do with it and starts over.
    assert advance(trail("9", 100, account="43"))
    assert runner.kept("42") is None


def test_every_currency_is_kept_and_replaced_together(runner) -> None:
    def both(asked):
        reading = WalletReading(Decimal("1"), asked, asked + 1)
        return WalletTrail("42", BalanceTrail(7, {"USDC": reading, "USDT": reading}))

    with runner.outbox.scoped_connection(write=True) as connection:
        assert advance_wallet_trail(connection, runner.instance, both(5))
        assert advance_wallet_trail(connection, runner.instance, trail("1", 6))
    assert runner.kept("42") == trail("1", 6)


# ---- the watch -----------------------------------------------------------------------


def seen(asked: int, *, off: str | None = None, **more) -> WalletObservation:
    return WalletObservation(
        trail("1", asked), {} if off is None else {"USDT": Decimal(off)}, **more
    )


def test_wallet_health_preserves_read_time_and_refusal_until_a_new_observation(runner) -> None:
    loop = runner.process()
    instance = str(runner.instance)

    def step(answer, reason, when):
        runner.wallet = [answer]
        runner.run(MIDNIGHT, watch=True, loop=loop)
        assert loop.wallet_readings() == {instance: {"last_read_at": when, "reason": reason}}

    assert loop.wallet_readings()[instance] == {"last_read_at": None, "reason": "not_read_yet"}
    first = "2026-10-12T00:00:00.123Z"
    ms = int(MIDNIGHT.timestamp()) * 1000 + 123
    step(seen(500, read_at_ms=ms), None, first)
    step(RuntimeError("secret details"), "read_failed", first)
    step(seen(500, read_at_ms=10**60), "read_failed", first)
    step(WalletReadRefused("credential_refused"), "credential_refused", first)
    step(None, "credential_refused", first)
    step(TimeoutError(), "credential_refused", first)
    step(WalletReadRefused("venue_refused"), "venue_refused", first)
    step(seen(600, off="1", read_at_ms=ms + 1000), None, "2026-10-12T00:00:01.123Z")
    assert runner.kept("42") == trail("1", 500)

    original = runner.deployment
    runner.deployment = replace(original, authority=replace(original.authority, generation=44))
    assert loop.wallet_readings()[instance] == {"last_read_at": None, "reason": "not_read_yet"}
    runner.deployment = replace(original, wallet_account_missing=True)
    assert loop.wallet_readings()[instance] == {"last_read_at": None, "reason": "account_not_named"}
    runner.deployment = replace(original, connector="binance")
    assert loop.wallet_readings()[instance] == {"last_read_at": None, "reason": "not_followed"}
    runner.deployment = replace(
        original, authority=replace(original.authority, trading_mode="sandbox")
    )
    assert loop.wallet_readings()[instance] == {"last_read_at": None, "reason": "not_followed"}
    runner.runner_fact_deployments = lambda: ()
    assert loop.wallet_readings() == {}


def test_the_watch_keeps_what_matched_and_nothing_else(runner) -> None:
    runner.wallet = [seen(500), seen(600, off="-3"), RuntimeError("no answer"), None]
    runner.run(day(0, 1), day(0, 2), day(0, 3), day(0, 4), watch=True)
    assert runner.kept("42") == trail("1", 500)
    assert runner.wallet == []


def test_a_transfer_the_balance_explains_ends_the_period_early(runner) -> None:
    loop = runner.process()
    runner.wallet = [seen(500), seen(600, transferred=True)]
    runner.run(day(0, 1), day(0, 2), watch=True, loop=loop)
    runner.run(day(0, 3), loop=loop)
    assert runner.periods() == named(day(0), day(0, 2))


def test_restart_during_the_transfer_wait_keeps_the_early_close(runner) -> None:
    runner.wallet = [seen(500), seen(600, transferred=True)]
    runner.run(day(0, 1), day(0, 2), watch=True)
    assert runner.kept("42") == trail("1", 600)
    # No new movement on restart. Neither the balance nor the request is replayed.
    runner.run(day(0, 2, 1, 59))
    assert runner.asked == []
    runner.run(day(0, 2, 2))
    runner.run(day(0, 2, 3), day(1, 0, 1))
    assert runner.periods() == named(day(0), day(0, 2), day(1))


def test_restart_does_not_skip_the_first_transfer_before_midnight(runner) -> None:
    runner.wallet = [seen(600, transferred=True)]
    runner.run(day(0, 23, 59), watch=True)
    runner.run(day(1, 0, 3), day(1, 1))
    assert runner.periods() == named(day(0), day(1))


def test_transfer_in_the_last_fraction_of_a_second_is_inside_its_period(runner) -> None:
    moment = day(0, 2) + timedelta(milliseconds=450)
    runner.wallet = [seen(600, transferred=True, read_at_ms=at_ms(moment))]
    loop = runner.run(moment, watch=True)
    runner.run(day(0, 2, 3), loop=loop)
    assert runner.periods() == named(day(0), day(0, 2, 0, 1))


def test_recurring_transfers_do_not_postpone_the_first_close_forever(runner) -> None:
    loop = runner.process()
    for minute in range(6):
        runner.wallet = [seen(600 + minute, transferred=True)]
        runner.run(day(0, 2, minute), watch=True, loop=loop)
        runner.run(day(0, 2, minute), loop=loop)
    assert runner.periods(), "the first group must finish despite continuing transfers"
    runner.run(day(0, 2, 10), day(0, 2, 11), day(0, 2, 12), day(1, 0, 1))
    assert runner.periods() == named(day(0), day(0, 2, 1), day(0, 2, 3), day(0, 2, 5), day(1))


def test_pending_transfer_closes_are_only_for_their_generation(runner) -> None:
    runner.wallet = [seen(600, transferred=True)]
    runner.run(day(0, 2), watch=True)
    authority = runner.deployment.authority
    runner.deployment = replace(
        runner.deployment, authority=replace(authority, generation=authority.generation + 1)
    )
    runner.run(day(0, 3), day(1, 0, 1))
    assert runner.periods() == named(day(0), day(1))
    assert not asyncio.run(
        runner.progress.pending_wallet_closes(runner.instance, authority.generation)
    )


def test_pending_close_and_wallet_progress_roll_back_together(runner, monkeypatch) -> None:
    from custos.core import ledger_progress

    runner.wallet = [seen(500), seen(600, transferred=True)]
    write = ledger_progress.request_wallet_close

    def fail(*args):
        write(*args)
        raise RuntimeError("disk full")

    monkeypatch.setattr(ledger_progress, "request_wallet_close", fail)
    runner.run(day(0, 1), day(0, 2), watch=True)
    assert runner.kept("42") == trail("1", 500)
    assert not asyncio.run(
        runner.progress.pending_wallet_closes(
            runner.instance, runner.deployment.authority.generation
        )
    )
    runner.run(day(0, 3))
    assert not runner.asked


def test_a_delayed_repeat_does_not_reopen_a_reported_interval(runner) -> None:
    generation = runner.deployment.authority.generation
    request = (generation, day(0, 2))
    for _ in range(2):
        runner.progress.advance_wallet_trail_sync(
            runner.instance, trail("1", 500), close_request=request
        )
    assert asyncio.run(runner.progress.pending_wallet_closes(runner.instance, generation)) == [
        day(0, 2)
    ]
    runner.run(day(0, 3))
    runner.progress.advance_wallet_trail_sync(
        runner.instance, trail("1", 600), close_request=request
    )
    assert not asyncio.run(runner.progress.pending_wallet_closes(runner.instance, generation))
    runner.run(day(0, 4))
    assert runner.periods() == named(day(0), day(0, 2))


def at_ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


@pytest.mark.parametrize("transfer", [True, False])
@pytest.mark.parametrize("before", [True, False])
def test_a_row_posted_after_its_period_went_out_is_said(runner, transfer, before) -> None:
    """A transfer also holds the balance back, so that the next period says it is missing."""
    loop = runner.process()
    runner.run(day(0, 10), day(1, 0, 1), loop=loop)
    row = UnexplainedRow("income_posted_late", "X", 7, "USDT")
    late = LateRow(row, at_ms(day(1)) - before, transfer)
    runner.wallet = [seen(500), seen(600, late=(late,), transferred=transfer)]
    runner.run(day(1, 1), day(1, 2), loop=loop, watch=True)
    assert [report["structured_fields"]["reason"] for report in runner.reports] == (
        ["income_posted_late"] if before else []
    )
    held = before and transfer
    assert runner.kept("42") == trail("1", 500 if held else 600)
    runner.run(day(1, 3), loop=loop)
    assert len(runner.asked) == (2 if transfer and not before else 1)


def test_a_late_row_is_not_said_before_any_period_is_known(runner) -> None:
    late = LateRow(UnexplainedRow("income_posted_late", "X", 7, "USDT"), 1, True)
    runner.wallet = [seen(500, late=(late,))]
    runner.run(day(0, 1), watch=True)
    assert runner.reports == []
    assert runner.kept("42") == trail("1", 500)


def test_a_watch_that_sees_no_transfer_ends_nothing(runner) -> None:
    loop = runner.process()
    runner.wallet = [seen(500), seen(600, off="1")]
    runner.run(day(0, 1), day(0, 2), watch=True, loop=loop)
    runner.run(day(0, 3), loop=loop)
    assert runner.asked == []


def test_no_balance_is_moved_on_past_a_row_that_could_not_be_said(runner) -> None:
    row = UnexplainedRow("income_kind_unknown", "NEW", 1, "USDT")
    runner.wallet = [seen(500), seen(600, unexplained=(row,)), seen(700, unexplained=(row,))]
    broken = [RuntimeError("the log is full")]
    keep = runner.sign_runner_report

    def sign(instance, **report):
        if broken:
            raise broken.pop()
        keep(instance, **report)

    runner.sign_runner_report = sign
    loop = runner.process()
    runner.run(day(0, 1), day(0, 2), watch=True, loop=loop)
    assert runner.kept("42") == trail("1", 500)
    runner.run(day(0, 3), watch=True, loop=loop)
    assert runner.kept("42") == trail("1", 700)
    assert [report["message"] for report in runner.reports] == ["wallet_income_unexplained"]


def unmatched(*numbers: int, reason: str = "transfer_unmatched") -> tuple[UnexplainedRow, ...]:
    return tuple(UnexplainedRow(reason, "TRANSFER", number, "USDT") for number in numbers)


def test_a_transfer_nobody_can_explain_is_said_with_its_period(runner) -> None:
    runner.answer = {
        "completeness": {**COMPLETE, "cash_flows_complete": False},
        "unexplained_rows": unmatched(7, reason="transfer_unexplained"),
    }
    runner.run(day(0, 10), day(1, 0, 1))
    assert runner.periods() == named(day(0), day(1))
    (report,) = runner.reports
    assert report["structured_fields"] == {
        "reason": "transfer_unexplained",
        "rows": 1,
        "detail": [{"kind": "TRANSFER", "id": "7", "currency": "USDT"}],
    }


def test_a_transfer_waited_for_is_not_said_before_the_wait_is_over(runner) -> None:
    runner.answer = {
        "cash_flows_may_settle": True,
        "completeness": {**COMPLETE, "cash_flows_complete": False},
        "unexplained_rows": unmatched(7),
    }
    loop = runner.process()
    runner.run(day(0, 10), day(1, 0, 1), loop=loop)
    assert (runner.periods(), runner.reports) == ([], [])
    runner.run(day(1, 1), loop=loop)
    assert len(runner.periods()) == len(runner.reports) == 1


def test_a_period_goes_out_when_its_transfer_could_not_be_said(runner) -> None:
    def refuse(_instance, **_report):
        raise RuntimeError("the log is full")

    runner.sign_runner_report = refuse
    runner.answer = {"unexplained_rows": unmatched(7)}
    runner.run(day(0, 10), day(1, 0, 1))
    assert runner.periods() == named(day(0), day(1))


def test_the_watch_and_the_period_say_one_transfer_once(runner) -> None:
    loop = runner.process()
    (row,) = unmatched(7, reason="income_currency_not_settled")
    runner.wallet = [seen(500, unexplained=(row,))]
    runner.run(day(0, 10), watch=True, loop=loop)
    runner.answer = {"unexplained_rows": unmatched(7)}
    runner.run(day(0, 11), day(1, 0, 1), loop=loop)
    assert len(runner.reports) == 1


# ---- what is said --------------------------------------------------------------------


class Said:
    def __init__(self) -> None:
        self.now, self.rows = 0.0, []
        self.reports = WalletReports(
            lambda **report: self.rows.append(report),
            clock=lambda: self.now,
            now_ns=lambda: 1_790_000_000_000_000_000 + int(self.now * 1e9),
        )

    def at(self, second: float, observation: WalletObservation) -> list[dict]:
        self.now = second
        before = len(self.rows)
        self.reports.observe(observation)
        return self.rows[before:]


def test_a_balance_that_differs_is_said_after_five_minutes_and_once() -> None:
    said = Said()
    assert said.at(0, seen(1, off="-20")) == []
    assert said.at(299, seen(1, off="-20")) == []
    (report,) = said.at(300, seen(1, off="-20.50"))
    assert (report["level"], report["component"], report["message"]) == (
        "ERROR",
        "custos.cash_ledger",
        "wallet_balance_unexplained",
    )
    fields = report["structured_fields"]
    assert fields == {
        "hold_id": fields["hold_id"],
        "reason": "balance_differs_from_income",
        "currency": "USDT",
        "difference": "-20.50",
        "since": "2026-09-21T14:13:20Z",
        "at_start": True,
    }
    assert said.at(900, seen(1, off="-20")) == []

    (end,) = said.at(960, seen(2))
    assert (end["level"], end["message"]) == ("INFO", "wallet_balance_explained")
    assert end["structured_fields"]["hold_id"] == fields["hold_id"]
    assert end["structured_fields"]["detail"] == "960"
    assert said.at(1000, seen(3)) == []


def test_a_balance_that_settles_in_time_is_not_said_and_the_wait_starts_over() -> None:
    said = Said()
    assert said.at(0, seen(1, off="5")) == said.at(200, seen(2)) == []
    assert said.at(250, seen(2, off="5")) == said.at(500, seen(2, off="5")) == []
    (report,) = said.at(550, seen(2, off="5"))
    assert report["structured_fields"]["at_start"] is False


def test_every_currency_that_differed_at_the_start_says_so() -> None:
    said = Said()
    both = replace(seen(1), differences={"USDC": Decimal("1"), "USDT": Decimal("2")})
    said.at(0, both)
    reports = said.at(300, both)
    assert [
        (report["structured_fields"]["currency"], report["structured_fields"]["at_start"])
        for report in reports
    ] == [("USDC", True), ("USDT", True)]


def test_unexplained_rows_are_said_once_by_reason_with_a_bounded_list() -> None:
    said = Said()
    rows = tuple(UnexplainedRow("income_kind_unknown", "NEW", n, "USDT") for n in range(25))
    other = UnexplainedRow("income_kind_not_carried", "API_REBATE", 3, "USDT")
    first, second = said.at(0, seen(1, unexplained=(*rows, other)))
    assert first["structured_fields"]["reason"] == "income_kind_not_carried"
    fields = second["structured_fields"]
    assert (fields["rows"], len(fields["detail"])) == (25, 20)
    assert fields["detail"][0] == {"kind": "NEW", "id": "0", "currency": "USDT"}
    assert said.at(60, seen(2, unexplained=(*rows, other))) == []


def test_a_transfer_without_its_other_side_is_said_after_five_minutes_and_once() -> None:
    said = Said()

    def look(second: float, *numbers: int, last: bool = False) -> list[dict]:
        said.now, before = second, len(said.rows)
        said.reports.observe_period(unmatched(*numbers), last=last)
        return said.rows[before:]

    assert look(0, 7) == look(299, 7) == []
    (report,) = look(300, 7, 8)
    assert (report["level"], report["message"]) == ("ERROR", "wallet_income_unexplained")
    assert [row["id"] for row in report["structured_fields"]["detail"]] == ["7"]
    assert look(400, 7, 8) == []
    # Found in between, so the wait of the second one starts over.
    assert look(500) == look(700, 8) == []
    (report,) = look(701, 7, 8, last=True)
    assert [row["id"] for row in report["structured_fields"]["detail"]] == ["8"]
