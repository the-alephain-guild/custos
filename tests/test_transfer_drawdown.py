"""Signed transfer evidence must travel with the period it belongs to."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from tests.test_ledger_periods import COMPLETE, Runner, day, trail


@pytest.fixture
def runner(tmp_path, monkeypatch):
    return Runner(tmp_path / "state.sqlite3", monkeypatch)


def flow(amount: str, number: int = 1, *, when=None):
    incoming = Decimal(amount) > 0
    own = {"wallet_type": "usdm_futures", "sub_account": "42"}
    other = {"wallet_type": "spot", "sub_account": "42"}
    return {
        "cash_flow_id": f"42:usdm_futures:TRANSFER:{number}",
        "kind": "internal_transfer",
        "from": other if incoming else own,
        "to": own if incoming else other,
        "counterparty_uid": None,
        "currency": "USDT",
        "amount": str(abs(Decimal(amount))),
        "fee": "0",
        "fee_currency": "USDT",
        "occurred_at": (when or day(0, 23, 58)).isoformat(),
        "external_reference": None,
        "destination": None,
    }


def answer(*flows, equity="900", wallet="905"):
    return {
        "balances": [
            {
                "wallet_type": "usdm_futures",
                "sub_account": "42",
                "asset": "USDT",
                "currency": "USDT",
                "total": equity,
                "available": "0",
            }
        ],
        "sub_account": "42",
        "valuation_wallet_type": "usdm_futures",
        "valuation_sub_account": "42",
        "venue_wallet_balances": {"USDT": wallet},
        "cash_flows": flows,
        "wallet_trail": trail(wallet, int(day(1).timestamp()) * 1000),
    }


def reports(runner):
    return [f for f in runner.facts() if f.get("component") == "custos.equity_change"]


def test_transfer_follows_equity_not_wallet_and_survives_restart(runner):
    runner.answer = answer(flow("-100"))
    runner.run(day(0, 8), day(1, 0, 1))
    (report,) = reports(runner)
    assert report["message"] == "equity_change_counted"
    fields = report["structured_fields"]
    assert fields["currency"] == "USDT"
    assert Decimal(fields["amount"]) == -100
    assert Decimal(fields["ratio"]) == Decimal("0.9")
    assert fields["change_id"] == report["correlation_id"]
    assert report["causation_id"] is None
    assert runner.facts()[-1]["kind"] == "reconciliation_period_closed"
    runner.answer = answer()
    runner.run(day(2, 0, 1))
    assert reports(runner) == [report]
    assert len(runner.periods()) == 2


@pytest.mark.parametrize(
    "movements,equity,expected",
    [
        (["100"], "1000", "1.111111111111111112"),
        (["-100", "50"], "950", "0.95"),
        (["-50", "50"], "1000", "1"),
        (["-100"], "0", "0"),
    ],
)
def test_one_adjustment_for_the_net_movement(runner, movements, equity, expected):
    runner.answer = answer(*(flow(v, i + 1) for i, v in enumerate(movements)), equity=equity)
    runner.run(day(0, 8), day(1, 0, 1))
    (report,) = reports(runner)
    assert Decimal(report["structured_fields"]["ratio"]) == Decimal(expected)


@pytest.mark.parametrize("outgoing", ["-500", "-600"])
def test_intermediate_deposit_is_signed_in_time_order(runner, outgoing):
    runner.answer = answer(
        flow(outgoing, 2, when=day(0, 22)),
        flow("500", 1, when=day(0, 20)),
        equity=str(1500 + int(outgoing)),
    )
    runner.run(day(0, 8), day(1, 0, 1))
    (report,) = reports(runner)
    fields = report["structured_fields"]
    assert fields["movements"] == [
        {"at": day(0, 20).strftime("%Y-%m-%dT%H:%M:%SZ"), "amount": "500"},
        {"at": day(0, 22).strftime("%Y-%m-%dT%H:%M:%SZ"), "amount": outgoing},
    ]
    assert Decimal(fields["amount"]) == Decimal(500) + Decimal(outgoing)


@pytest.mark.parametrize("case", ["wallet", "account", "missing", "unmatched", "basis", "later"])
def test_uncertain_transfer_is_reported_without_moving_the_peak(runner, case):
    evidence = answer(flow("100"))
    if case == "wallet":
        evidence["venue_wallet_balances"] = {"USDT": "999"}
    elif case == "account":
        evidence["wallet_trail"] = trail("905", int(day(1).timestamp()) * 1000, account="7")
    elif case == "missing":
        evidence["balances"] = []
    elif case == "unmatched":
        evidence["completeness"] = {**COMPLETE, "cash_flows_complete": False}
    elif case == "basis":
        evidence = answer(flow("100"), equity="99")
    elif case == "later":
        evidence["cash_flows"] = [flow("100"), flow("20", 2, when=day(1))]
        evidence["observed_through"] = day(1) + timedelta(seconds=5)
    runner.answer = evidence
    runner.run(day(0, 8), day(1, 0, 1))
    (report,) = reports(runner)
    assert report["message"] == "equity_change_unresolved"
    assert report["level"] == "ERROR"
    assert "ratio" not in report["structured_fields"]
    assert len(runner.periods()) == 1


def test_verified_binance_income_reaches_the_outbox_with_the_close(runner, monkeypatch):
    from tests.engines.nautilus.test_binance_cash_ledger import (
        FIRST,
        Venue,
        from_master,
        spot_to_futures,
    )

    venue = Venue(monkeypatch)
    assert venue.follow()
    venue.watch(FIRST - 1000)
    venue.move("TRANSFER", 7, "50", FIRST + 100)
    venue.move("TRANSFER", 8, "-20", FIRST + 200)
    venue.own = [spot_to_futures(7, "50", FIRST + 90)]
    venue.sub = [from_master(8, "20", FIRST + 210, direction=2)]

    async def ledger(_instance, start, end):
        return venue.close(start, end)

    monkeypatch.setattr(runner, "runner_fact_venue_ledger", ledger)
    runner.run(day(0, 8), day(1, 0, 1))
    (report,) = reports(runner)
    assert report["message"] == "equity_change_counted"
    fields = report["structured_fields"]
    assert fields["transfers"] == 2
    assert Decimal(fields["amount"]) == 30
    assert Decimal(fields["ratio"]) == Decimal("1.03")


def test_failed_progress_commit_retries_without_duplicating_the_transfer(runner, monkeypatch):
    from custos.core import runner_fact_producer as producer

    runner.answer = answer(flow("-100"))
    before = producer.record_reported_through

    def fail(*args):
        before(*args)
        raise RuntimeError("disk full")

    monkeypatch.setattr(producer, "record_reported_through", fail)
    loop = runner.run(day(0, 8), day(1, 0, 1))
    assert runner.facts() == []
    monkeypatch.setattr(producer, "record_reported_through", before)
    runner.run(day(1, 0, 2), day(1, 0, 3), loop=loop)
    assert len(reports(runner)) == len(runner.periods()) == 1


def test_a_transfer_after_close_belongs_only_to_the_next_period(runner):
    runner.answer = answer(flow("100", when=day(1)))
    runner.answer["observed_through"] = day(1) + timedelta(seconds=5)
    runner.run(day(0, 8), day(1, 0, 1))
    assert reports(runner) == []
    assert len(runner.periods()) == 1
    runner.answer = answer(flow("100", when=day(1)), equity="1100", wallet="1100")
    runner.answer["wallet_trail"] = trail("1100", int(day(2).timestamp() * 1000))
    runner.run(day(2, 0, 1), day(2, 0, 2))
    (report,) = reports(runner)
    assert report["message"] == "equity_change_counted"
    assert Decimal(report["structured_fields"]["ratio"]) == Decimal("1.1")


def test_transfer_seen_before_restart_is_signed_once_after_retry(runner, monkeypatch):
    from custos.core import runner_fact_producer as producer
    from tests.engines.nautilus.test_binance_cash_ledger import FIRST, UID, Venue, spot_to_futures

    venue = Venue(monkeypatch)
    assert venue.follow()
    venue.watch(FIRST - 1000)
    venue.move("TRANSFER", 7, "50", FIRST + 100)
    venue.own = [spot_to_futures(7, "50", FIRST + 90)]
    observation = venue.watch(FIRST + 1000)
    assert observation.transferred and observation.matched
    runner.wallet = [observation]
    runner.run(day(0, 0, 0, 1), watch=True)

    async def ledger(_instance, start, end):
        # A restart reads only the balance the transaction actually committed.
        venue.kept = runner.kept(UID)
        return venue.close(start, end)

    monkeypatch.setattr(runner, "runner_fact_venue_ledger", ledger)
    write = producer.record_reported_through

    def fail(*args):
        write(*args)
        raise RuntimeError("disk full")

    monkeypatch.setattr(producer, "record_reported_through", fail)
    runner.run(day(0, 0, 3))
    assert not runner.facts()
    monkeypatch.setattr(producer, "record_reported_through", write)
    runner.run(day(0, 0, 4))
    runner.run(day(0, 1), day(1, 0, 1))
    assert len(runner.periods()) == 2
    (report,) = reports(runner)
    assert report["message"] == "equity_change_counted"
    assert report["structured_fields"]["transfers"] == 1
    assert Decimal(report["structured_fields"]["amount"]) == 50


def test_too_many_transfers_keep_the_ledger_but_refuse_a_partial_ratio(runner):
    runner.answer = answer(*(flow("1", i) for i in range(129)), equity="1129")
    runner.run(day(0, 8), day(1, 0, 1))
    (report,) = reports(runner)
    assert report["message"] == "equity_change_unresolved"
    assert report["structured_fields"]["transfers"] == 129
    assert "movements" not in report["structured_fields"]
    assert "ratio" not in report["structured_fields"]


def signed_period_sample(*, matched: bool, multiple: bool = False):
    """Produce a disposable signed LIVE-mode batch for the Rust receiver test."""
    import asyncio
    import json
    import tempfile
    from dataclasses import replace
    from pathlib import Path

    with tempfile.TemporaryDirectory() as scratch, pytest.MonkeyPatch.context() as patch:
        node = Runner(Path(scratch) / "state.sqlite3", patch)
        node.deployment = replace(
            node.deployment, authority=replace(node.deployment.authority, trading_mode="live")
        )
        node.answer = answer(flow("-100"))
        if multiple:
            node.answer = answer(flow("500", when=day(0, 20)), flow("-600", 2, when=day(0, 22)))
        if not matched:
            node.answer["completeness"] = {**COMPLETE, "cash_flows_complete": False}
        node.run(day(0, 8), day(1, 0, 1))
        (signed,) = [
            json.loads(batch.payload)
            for batch in asyncio.run(node.outbox.pending(limit=20))
            if b"custos.equity_change" in batch.payload
        ]
        return {"public_key": node.key.public_key().public_bytes_raw().hex(), "envelope": signed}


if __name__ == "__main__":
    import json

    samples = [signed_period_sample(matched=ok) for ok in (True, False)]
    samples.append(signed_period_sample(matched=True, multiple=True))
    print(json.dumps(samples))
