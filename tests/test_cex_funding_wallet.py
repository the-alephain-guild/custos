"""The funding wallet has its own coverage beside the reconciled trading wallet."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import timedelta

import pytest
from structlog.testing import capture_logs

from custos.core.runner_fact_producer import VenueWalletLedgerWindow
from custos.engines.nautilus import local_cex_host
from custos.engines.nautilus.cex_recovery import CexFundingWindow, CexRecoveryError
from custos.engines.nautilus.ledger_http import VenueLedgerError
from tests.test_cex_reconciliation import BASE, Venue


def movement(identity, *, at, amount="5", kind="130"):
    return {
        "venue_id": identity,
        "venue_kind": kind,
        "currency": "USDT",
        "amount_delta": amount,
        "occurred_at": at.isoformat(),
    }


class OkxSource(Venue):
    recovery_connector = "okx_perpetual"

    def __init__(self):
        super().__init__()
        self.funding = []
        self.funding_error = None
        self.funding_reads = []

    async def validate_recovery_account(self):
        pass

    async def collect_recovery(self, start, cutoff):
        return replace(
            await self.collect(start, cutoff),
            venue="OKX",
            wallet_ledger=VenueWalletLedgerWindow("trading", "fixture-wallet", ()),
        )

    async def collect_recovery_funding(self, start, end):
        self.funding_reads.append((start, end))
        if self.funding_error is not None:
            raise self.funding_error
        rows = [row for row in self.funding if start.isoformat() <= row["occurred_at"]]
        rows = [row for row in rows if row["occurred_at"] < end.isoformat()]
        return CexFundingWindow("fixture-profile", "fixture-custody", "f" * 64, tuple(rows))


@pytest.fixture
def source():
    return OkxSource()


async def observe(root, source, **options):
    return await local_cex_host.run_local_cex_observer(
        root, "demo-okx", "BTC-USDT", source, now=lambda: source.observed, **options
    )


def recorded(root, kind):
    database = root / "cex-observer-okx_perpetual-demo-okx" / "history.sqlite3"
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as connection:
        rows = connection.execute(
            "SELECT payload FROM execution_event WHERE kind=? ORDER BY sequence", (kind,)
        ).fetchall()
    return [json.loads(payload) for (payload,) in rows]


async def test_funding_movements_are_recorded_with_their_own_boundary(tmp_path, source):
    source.funding = [movement("11", at=BASE + timedelta(seconds=1))]
    status = await observe(tmp_path, source, initialize=True)

    assert status.funding_covered_through == status.covered_through
    assert status.funding_movement_count == 1
    assert status.wallet_movement_count == 0
    assert not status.venue_reported_cash_flows_complete
    assert recorded(tmp_path, "cex_funding_movement") == [
        {
            "venue_id": "11",
            "venue_kind": "130",
            "currency": "USDT",
            "amount_delta": "5",
            "occurred_at": "2026-12-07T00:00:01Z",
            "wallet_type": "funding",
        }
    ]
    (boundary,) = recorded(tmp_path, "cex_funding_boundary")
    assert boundary["source_profile"] == "fixture-profile"
    assert boundary["custody_scope"] == "fixture-custody"
    assert boundary["content_digest"] == "f" * 64


@pytest.mark.parametrize(
    "error", [VenueLedgerError("unsupported endpoint"), ConnectionError("fixture disconnected")]
)
async def test_an_unread_funding_wallet_keeps_the_trading_reconciliation(tmp_path, source, error):
    first = await observe(tmp_path, source, initialize=True)
    source.observed += timedelta(hours=1)
    source.funding = [movement("12", at=first.covered_through + timedelta(minutes=5))]
    source.funding_error = error
    with capture_logs() as logs:
        behind = await observe(tmp_path, source)
    assert behind.execution_reconciled
    assert behind.covered_through == source.observed
    assert behind.funding_covered_through == first.covered_through
    assert behind.funding_movement_count is None
    assert [
        (entry["event"], entry["reason"]) for entry in logs if entry["log_level"] == "warning"
    ] == [("cex_funding_wallet_unread", type(error).__name__)]

    source.observed += timedelta(hours=1)
    source.funding_error = None
    caught_up = await observe(tmp_path, source)
    assert caught_up.funding_covered_through == caught_up.covered_through
    assert caught_up.funding_movement_count == 1
    assert recorded(tmp_path, "cex_funding_boundary")[-1]["coverage_from"] == "2026-12-07T00:00:02Z"


async def test_a_funding_wallet_never_read_is_covered_from_the_start_of_the_store(tmp_path, source):
    source.funding = [movement("13", at=BASE + timedelta(seconds=1))]
    source.funding_error = VenueLedgerError("unsupported endpoint")
    first = await observe(tmp_path, source, initialize=True)
    assert first.funding_covered_through is None
    source.observed += timedelta(days=3)
    source.funding_error = None
    status = await observe(tmp_path, source)
    assert source.funding_reads[-1][0] == source.funding_reads[0][0]
    assert status.funding_movement_count == 1


async def test_a_movement_the_venue_posts_late_is_still_recorded_once(tmp_path, source):
    known = movement("14", at=BASE + timedelta(seconds=1))
    source.funding = [known]
    first = await observe(tmp_path, source, initialize=True)
    late = movement("15", at=first.covered_through - timedelta(milliseconds=500), amount="-2")
    source.funding = [known, late]
    source.observed += timedelta(minutes=1)
    status = await observe(tmp_path, source)
    assert status.funding_movement_count == 1
    assert [row["venue_id"] for row in recorded(tmp_path, "cex_funding_movement")] == ["14", "15"]


async def test_a_long_covered_store_rereads_only_the_last_day(tmp_path, source):
    await observe(tmp_path, source, initialize=True)
    source.observed += timedelta(days=10)
    second = await observe(tmp_path, source)
    source.observed += timedelta(minutes=1)
    await observe(tmp_path, source)
    assert source.funding_reads[-1][0] == second.funding_covered_through - timedelta(days=1)


async def test_a_rewritten_funding_movement_stops_the_observer(tmp_path, source):
    row = movement("16", at=BASE + timedelta(seconds=1))
    source.funding = [row]
    first = await observe(tmp_path, source, initialize=True)
    source.observed += timedelta(minutes=1)
    source.funding = [{**row, "amount_delta": "7"}]
    with pytest.raises(ValueError, match="conflicts with durable bytes"):
        await observe(tmp_path, source)
    assert len(recorded(tmp_path, "cex_funding_boundary")) == 1

    source.funding = [row]
    source.observed += timedelta(minutes=1)
    status = await observe(tmp_path, source)
    assert status.funding_covered_through > first.funding_covered_through


async def test_a_store_copied_before_its_funding_was_recorded_is_refused(
    tmp_path, source, monkeypatch
):
    directory = tmp_path / "cex-observer-okx_perpetual-demo-okx"
    earlier = tmp_path / "earlier.sqlite3"
    collect = source.collect_recovery_funding

    async def copy_then_collect(start, end):
        with (
            closing(sqlite3.connect(directory / "history.sqlite3")) as current,
            closing(sqlite3.connect(earlier)) as copy,
        ):
            current.backup(copy)
        return await collect(start, end)

    monkeypatch.setattr(source, "collect_recovery_funding", copy_then_collect)
    await observe(tmp_path, source, initialize=True)
    with (
        closing(sqlite3.connect(earlier)) as copy,
        closing(sqlite3.connect(directory / "history.sqlite3")) as current,
    ):
        copy.backup(current)
    source.observed += timedelta(minutes=1)
    with pytest.raises(CexRecoveryError, match="covered revision differs"):
        await observe(tmp_path, source)


async def test_two_versions_of_one_movement_in_a_window_are_refused(tmp_path, source):
    row = movement("17", at=BASE + timedelta(seconds=1))
    source.funding = [row, {**row, "currency": "BTC"}]
    with pytest.raises(CexRecoveryError, match="conflicting facts"):
        await observe(tmp_path, source, initialize=True)
    assert recorded(tmp_path, "cex_funding_movement") == []


async def test_a_movement_outside_the_requested_window_is_refused(tmp_path, source, monkeypatch):
    async def escaped(start, end):
        return CexFundingWindow("p", "c", "f" * 64, (movement("18", at=end),))

    monkeypatch.setattr(source, "collect_recovery_funding", escaped)
    with pytest.raises(CexRecoveryError, match="escaped"):
        await observe(tmp_path, source, initialize=True)
    assert recorded(tmp_path, "cex_funding_boundary") == []


async def test_a_watching_observer_reports_the_lag_and_recovers(tmp_path, source):
    import asyncio

    stop = asyncio.Event()
    reports = []

    def report(state, status):
        reports.append((state, status.funding_covered_through == status.covered_through))
        source.observed += timedelta(seconds=1)
        source.funding_error = VenueLedgerError("busy") if len(reports) == 1 else None
        if len(reports) == 3:
            stop.set()

    await observe(tmp_path, source, initialize=True, interval=0.001, stop=stop, report=report)
    assert reports == [("reconciled", True), ("reconciled", False), ("reconciled", True)]


async def test_the_okx_reader_returns_signed_changes_and_its_custody_limit():
    from tests.engines.nautilus.test_okx_funding_bill_window import (
        END,
        START,
        FundingSource,
        funding_bill,
    )

    reader = FundingSource(
        {
            None: [
                funding_bill("300", balChg="-1.50", type="131"),
                funding_bill("200", balChg="0"),
            ],
            "200": [],
        },
        identities=[("42", "7")] * 3,
    )
    window = await reader.collect_recovery_funding(START, END)
    assert [dict(row) for row in window.movements] == [
        {
            "venue_id": "300",
            "venue_kind": "131",
            "currency": "USDT",
            "amount_delta": "-1.50",
            "occurred_at": START.isoformat(),
        }
    ]
    assert window.source_profile == "funding-history-bill-id-default-custody-v1"
    assert window.custody_scope == "venue-default-not-all-custody-providers"
    assert len(window.content_digest) == 64


async def test_the_okx_reader_refuses_an_ambiguous_account(monkeypatch):
    from tests.engines.nautilus.test_okx_funding_bill_window import END, START, FundingSource

    reader = FundingSource({None: []}, identities=[("42", "7"), ("43", "7"), ("43", "7")])
    with pytest.raises(VenueLedgerError, match="differs from the expected identity"):
        await reader.collect_recovery_funding(START, END)
