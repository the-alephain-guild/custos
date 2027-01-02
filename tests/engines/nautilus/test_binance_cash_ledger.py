"""The ledger source with its wallet followed, against a venue that keeps its own books.

The venue here holds one balance and the rows that made it. What it answers is what the
account would show at the time of the question, so a balance and the income can disagree
only where a test makes them.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import parse_qsl, urlsplit

import pytest
from structlog.testing import capture_logs

from custos.core.ledger_progress import WalletTrail
from custos.core.wallet_watch import UnexplainedRow
from custos.engines.nautilus.binance_cash_flow_mapping import OWN_WALLET_TYPES
from custos.engines.nautilus.binance_income_window import LATE_POST_MS
from custos.engines.nautilus.binance_ledger import (
    BinanceVenueLedgerError,
    BinanceVenueLedgerSource,
)
from custos.engines.nautilus.ledger_http import VenueLedgerError

START = datetime(2026, 10, 12, tzinfo=UTC)
CLOSE = START + timedelta(days=1)
DAY = 86_400_000
FIRST = int(START.timestamp() * 1000)
LAST = FIRST + DAY
UID = "987654321"


class Venue:
    """One USD-M account. Its clock moves on by a millisecond with every request."""

    def __init__(
        self,
        monkeypatch,
        *,
        mode="live",
        uid=UID,
        connector="binance_perpetual",
        pairs=("BTC-USDT",),
    ) -> None:
        self.now = FIRST - 1000
        self.opening = Decimal("1000")
        self.currencies = sorted({pair.split("-")[1] for pair in pairs})
        self.while_reading: list[tuple] = []
        self.rows: list[dict] = []
        self.hidden: set[int] = set()
        # When a row is posted, where that is after the time it carries.
        self.posted: dict[int, int] = {}
        self.own: list[dict] = []
        self.sub: list[dict] = []
        self.requests: list[tuple[str, str, dict]] = []
        self.refuses: set[str] = set()
        self.kept: WalletTrail | None = None
        venue = {} if uid is None else {"binance_uid": uid}
        self.source = BinanceVenueLedgerSource(
            spec={
                "trading_mode": mode,
                "connector": connector,
                "pairs": list(pairs),
                "nautilus_config": {"venue": venue},
            },
            credential={"api_key": "k", "api_secret": "s"},
        )
        monkeypatch.setattr(
            BinanceVenueLedgerSource,
            "_request_json",
            lambda _self, url, *, headers: self.answer(url),
        )

    def follow(self) -> bool:
        def load(account):
            return self.kept if self.kept and self.kept.account == account else None

        return self.source.follow_wallet(load)

    def move(self, kind, number, amount, at, *, asset="USDT", symbol=None) -> None:
        self.rows.append(
            {
                "incomeType": kind,
                "tranId": number,
                "income": amount,
                "asset": asset,
                "symbol": ("" if kind == "TRANSFER" else "BTCUSDT") if symbol is None else symbol,
                "time": at,
                "info": kind,
                "tradeId": "",
            }
        )

    def is_posted(self, row) -> bool:
        return max(row["time"], self.posted.get(row["tranId"], 0)) <= self.now

    def answer(self, url: str):
        parts = urlsplit(url)
        query = dict(parse_qsl(parts.query))
        self.requests.append((parts.hostname or "", parts.path, query))
        self.now += 1
        if parts.path in self.refuses:
            raise BinanceVenueLedgerError("Binance HTTP 401: no permission")
        return getattr(self, "at_" + parts.path.rsplit("/", 1)[-1])(query)

    def at_time(self, _query):
        return {"serverTime": self.now}

    def at_account(self, _query):
        # What happens on the venue while the balance is on its way.
        while self.while_reading:
            kind, number, amount = self.while_reading.pop()
            self.move(kind, number, amount, self.now)
        assets = []
        for currency in self.currencies:
            moved = [
                Decimal(row["income"])
                for row in self.rows
                if row["asset"] == currency and self.is_posted(row)
            ]
            names = ("walletBalance", "marginBalance", "availableBalance")
            balance = str(sum(moved, self.opening))
            assets.append({"asset": currency, **dict.fromkeys(names, balance)})
        return {"positions": [], "assets": assets}

    def at_positionRisk(self, _query):  # noqa: N802 - the venue's own name
        return []

    def at_userTrades(self, _query):  # noqa: N802 - the venue's own name
        return []

    def at_income(self, query):
        span = range(int(query["startTime"]), int(query["endTime"]) + 1)
        return sorted(
            (
                row
                for row in self.rows
                if row["time"] in span and self.is_posted(row) and row["tranId"] not in self.hidden
            ),
            key=lambda row: row["time"],
        )[: int(query["limit"])]

    def at_transfer(self, query):
        span = range(int(query["startTime"]), int(query["endTime"]) + 1)
        rows = [
            row for row in self.own if row["type"] == query["type"] and row["timestamp"] in span
        ]
        first = (int(query["current"]) - 1) * int(query["size"])
        return {"total": len(rows), "rows": rows[first : first + int(query["size"])]}

    def at_subUserHistory(self, query):  # noqa: N802 - the venue's own name
        span = range(int(query["startTime"]), int(query["endTime"]) + 1)
        return [
            row for row in self.sub if str(row["type"]) == query["type"] and row["time"] in span
        ]

    # What a runner does with it.
    def watch(self, at: int):
        self.now = at
        load = self.source._load_wallet_trail
        assert load is not None
        import asyncio

        seen = asyncio.run(self.source.observe_wallet())
        assert seen is not None
        if seen.matched:
            self.kept = seen.wallet
        return seen

    def close(self, start=START, closed_at=CLOSE):
        self.now = int(closed_at.timestamp() * 1000) + 1000
        evidence = self.source._collect(start, closed_at)
        if evidence.wallet_trail is not None:
            self.kept = evidence.wallet_trail
        return evidence


def spot_to_futures(number, amount, at, **changes):
    return {
        "asset": "USDT",
        "amount": amount,
        "type": "MAIN_UMFUTURE",
        "status": "CONFIRMED",
        "tranId": number,
        "timestamp": at,
        **changes,
    }


def from_master(number, amount, at, direction=1, **changes):
    spot, futures = "SPOT", "USDT_FUTURE"
    return {
        "counterParty": "master",
        "email": "someone@example.com",
        "type": direction,
        "asset": "USDT",
        "qty": amount,
        "fromAccountType": spot if direction == 1 else futures,
        "toAccountType": futures if direction == 1 else spot,
        "status": "SUCCESS",
        "tranId": number,
        "time": at,
        **changes,
    }


@pytest.fixture
def venue(monkeypatch) -> Venue:
    """An account whose balance was already matched just before the period began."""
    venue = Venue(monkeypatch)
    assert venue.follow()
    venue.watch(FIRST - 1000)
    venue.requests.clear()
    return venue


def complete(evidence) -> bool:
    return evidence.completeness["cash_flows_complete"]


# ---- a period ------------------------------------------------------------------------


def test_a_day_of_trading_is_complete_and_asks_for_no_transfer_history(venue) -> None:
    venue.move("FUNDING_FEE", 1, "-0.12345678", FIRST + 100)
    venue.move("REALIZED_PNL", 2, "3", FIRST + 200)
    venue.move("COMMISSION", 3, "-0.04", FIRST + 200)
    evidence = venue.close()
    assert complete(evidence)
    assert evidence.cash_flows == ()
    assert not evidence.cash_flows_may_settle
    assert {row["fee_id"] for row in evidence.fees} == {
        "income:1:FUNDING_FEE",
        "income:2:REALIZED_PNL",
    }
    assert {host for host, _path, _query in venue.requests} == {"fapi.binance.com"}
    assert venue.kept.trail.readings["USDT"].balance == Decimal("1002.83654322")


def test_the_account_is_named_by_its_uid_everywhere(venue) -> None:
    venue.move("TRANSFER", 7, "50", FIRST + 100)
    venue.sub = [from_master(7, "50", FIRST + 90)]
    evidence = venue.close()
    (flow,) = evidence.cash_flows
    assert (evidence.sub_account, evidence.valuation_sub_account) == (UID, UID)
    assert {row["sub_account"] for row in evidence.balances} == {UID}
    assert flow["to"] == {"wallet_type": "usdm_futures", "sub_account": UID}
    assert flow["from"] == {"wallet_type": "spot", "sub_account": None}
    assert flow["cash_flow_id"] == f"binance:live:{UID}:usdm_futures:TRANSFER:7"


def test_both_kinds_of_transfer_are_found_and_the_day_is_complete(venue) -> None:
    venue.move("TRANSFER", 7, "50", FIRST + 100)
    venue.move("TRANSFER", 8, "-20", FIRST + 200)
    venue.own = [spot_to_futures(7, "50", FIRST + 90)]
    venue.sub = [from_master(8, "20", FIRST + 210, direction=2)]
    evidence = venue.close()
    assert complete(evidence)
    assert [flow["kind"] for flow in evidence.cash_flows] == [
        "internal_transfer",
        "sub_account_transfer",
    ]
    asked = [(path, query) for host, path, query in venue.requests if host == "api.binance.com"]
    assert [query["type"] for path, query in asked if path == "/sapi/v1/asset/transfer"] == list(
        OWN_WALLET_TYPES
    )
    # Asked without a direction the venue answers outgoing transfers only.
    assert [query["type"] for path, query in asked if path.endswith("subUserHistory")] == ["1", "2"]
    for _path, query in asked:
        assert int(query["startTime"]) <= FIRST + 90
        assert int(query["endTime"]) >= FIRST + 210


def test_own_transfers_are_read_past_a_full_page(venue) -> None:
    venue.move("TRANSFER", 7, "50", FIRST + 100)
    others = [spot_to_futures(1000 + n, "1", FIRST - 60_000) for n in range(100)]
    venue.own = [*others, spot_to_futures(7, "50", FIRST + 90)]
    assert complete(venue.close())


def test_a_transfer_between_the_close_and_the_observation_is_in_this_snapshot(venue) -> None:
    venue.move("TRANSFER", 7, "50", LAST + 500)
    venue.move("FUNDING_FEE", 8, "-1", LAST + 500)
    venue.own = [spot_to_futures(7, "50", LAST + 500)]
    evidence = venue.close()
    assert complete(evidence)
    assert [flow["amount"] for flow in evidence.cash_flows] == ["50"]
    # The next period reports the fee; this one ended before it.
    assert evidence.fees == []

    following = venue.close(CLOSE, CLOSE + timedelta(days=1))
    assert complete(following)
    assert following.cash_flows == evidence.cash_flows
    assert [row["fee_id"] for row in following.fees] == ["income:8:FUNDING_FEE"]


def test_a_missing_row_keeps_the_day_open_until_it_is_there(venue) -> None:
    venue.move("REALIZED_PNL", 1, "4", FIRST + 100)
    venue.hidden = {1}
    evidence = venue.close()
    assert not complete(evidence)
    assert evidence.cash_flows_may_settle
    venue.hidden = set()
    assert complete(venue.close())


def test_the_first_period_of_an_account_is_incomplete_and_the_next_is_not(monkeypatch) -> None:
    venue = Venue(monkeypatch)
    venue.follow()
    first = venue.close()
    assert not complete(first)
    assert not first.cash_flows_may_settle
    # That period ended before the balance was first read, so the next one has a hole too.
    assert not complete(venue.close(CLOSE, CLOSE + timedelta(days=1)))
    assert complete(venue.close(CLOSE + timedelta(days=1), CLOSE + timedelta(days=2)))


def test_a_stop_over_a_funding_time_is_made_up_for(venue) -> None:
    """Nobody read for two days; the row is found and is trading, not a cash flow."""
    venue.move("FUNDING_FEE", 1, "-2", FIRST + DAY + 5)
    evidence = venue.close(START, START + timedelta(days=2))
    assert complete(evidence)
    assert [row["fee_id"] for row in evidence.fees] == ["income:1:FUNDING_FEE"]
    assert evidence.cash_flows == ()


def test_income_from_before_the_period_explains_the_balance_and_is_not_reported(venue) -> None:
    venue.move("FUNDING_FEE", 1, "-2", FIRST - 500)
    evidence = venue.close()
    assert complete(evidence)
    assert evidence.fees == []


@pytest.mark.parametrize(
    "path", ["/sapi/v1/asset/transfer", "/sapi/v1/sub-account/transfer/subUserHistory"]
)
def test_a_history_that_is_refused_leaves_the_rest_of_the_ledger(venue, path) -> None:
    venue.move("TRANSFER", 7, "50", FIRST + 100)
    venue.move("FUNDING_FEE", 8, "-1", FIRST + 100)
    venue.own = [spot_to_futures(7, "50", FIRST + 90)]
    venue.refuses = {path}
    evidence = venue.close()
    assert not complete(evidence)
    assert evidence.cash_flows == ()
    assert len(evidence.fees) == 1


@pytest.mark.parametrize(("others", "read"), [(198, True), (199, False)])
def test_a_sub_account_history_that_may_be_cut_is_not_used(venue, others, read) -> None:
    """The others went to another wallet, so only their number can be in the way."""
    venue.move("TRANSFER", 7, "50", FIRST + 100)
    venue.sub = [
        from_master(7, "50", FIRST),
        *(from_master(100 + n, "1", FIRST, toAccountType="SPOT") for n in range(others)),
    ]
    assert complete(venue.close()) is read


@pytest.mark.parametrize("answer", [{"rows": {}}, {"rows": [1]}, []])
def test_a_history_that_is_malformed_is_said_and_not_used(venue, monkeypatch, answer) -> None:
    venue.move("TRANSFER", 7, "50", FIRST + 100)
    venue.sub = [from_master(7, "50", FIRST)]
    monkeypatch.setattr(venue, "at_transfer", lambda _query: answer)
    with capture_logs() as logs:
        assert not complete(venue.close())
    assert "binance_transfer_history_unreadable" in {row["event"] for row in logs}


def test_transfers_hours_apart_are_both_found(venue) -> None:
    venue.move("TRANSFER", 7, "50", FIRST + 100)
    venue.move("TRANSFER", 8, "60", FIRST + DAY // 2)
    venue.own = [
        spot_to_futures(7, "50", FIRST + 100),
        spot_to_futures(8, "60", FIRST + DAY // 2),
    ]
    assert complete(venue.close())


def test_a_transfer_still_pending_is_waited_for(venue) -> None:
    venue.move("TRANSFER", 7, "50", FIRST + 100)
    venue.own = [spot_to_futures(7, "50", FIRST + 90, status="PENDING")]
    evidence = venue.close()
    assert not complete(evidence)
    assert evidence.cash_flows_may_settle
    assert evidence.unexplained_rows == (UnexplainedRow("transfer_pending", "TRANSFER", 7, "USDT"),)


def test_a_transfer_the_income_does_not_show_is_in_the_way(venue) -> None:
    venue.move("TRANSFER", 7, "50", FIRST + 100)
    venue.own = [spot_to_futures(7, "50", FIRST + 90), spot_to_futures(9, "60", FIRST + 95)]
    assert not complete(venue.close())


def test_transfers_that_do_not_match_are_named(venue) -> None:
    venue.move("TRANSFER", 7, "50", FIRST + 100)
    venue.move("TRANSFER", 8, "40", FIRST + 100)
    venue.own = [spot_to_futures(7, "51", FIRST + 90), spot_to_futures(9, "60", FIRST + 95)]
    evidence = venue.close()
    assert not complete(evidence)
    assert evidence.unexplained_rows == (
        UnexplainedRow("transfer_unexplained", "TRANSFER", 7, "USDT"),
        UnexplainedRow("transfer_unmatched", "TRANSFER", 8, "USDT"),
        UnexplainedRow("transfer_unmatched", "TRANSFER", 9, "USDT"),
    )


def test_a_row_posted_while_the_balance_is_read_is_accounted_for(venue, monkeypatch) -> None:
    read = BinanceVenueLedgerSource.read_wallet_balances

    def read_as_funding_settles(source):
        venue.while_reading = [("FUNDING_FEE", 5, "-1")]
        return read(source)

    monkeypatch.setattr(BinanceVenueLedgerSource, "read_wallet_balances", read_as_funding_settles)
    assert complete(venue.close())


def test_a_recovery_read_claims_no_cash_flows(venue) -> None:
    venue.now = LAST + 1000
    evidence = venue.source._collect(START, CLOSE, include_wallet=True)
    assert not complete(evidence)
    assert evidence.wallet_trail is None


def test_a_spot_account_is_not_followed(monkeypatch) -> None:
    venue = Venue(monkeypatch, connector="binance")
    assert not venue.follow()
    assert venue.source.wallet_account is None


def test_a_balance_outside_what_can_be_kept_exactly_is_refused(venue) -> None:
    venue.opening = Decimal("1.0000000000000000001")
    with pytest.raises(BinanceVenueLedgerError, match="exact range"):
        venue.close()


def test_demo_has_no_transfer_history_and_is_not_asked(monkeypatch) -> None:
    venue = Venue(monkeypatch, mode="testnet")
    venue.follow()
    venue.watch(FIRST - 1000)
    assert complete(venue.close())
    venue.move("TRANSFER", 7, "50", LAST + 5000)
    evidence = venue.close(CLOSE, CLOSE + timedelta(days=1))
    assert not complete(evidence)
    assert {host for host, _path, _query in venue.requests} == {"demo-fapi.binance.com"}


def test_a_specification_without_an_account_is_reported_as_before(monkeypatch) -> None:
    venue = Venue(monkeypatch, uid=None)
    assert not venue.follow()
    venue.move("FUNDING_FEE", 1, "-2", FIRST + 100)
    evidence = venue.close()
    assert not complete(evidence)
    assert (evidence.sub_account, evidence.wallet_trail) == (None, None)
    assert len(evidence.fees) == 1
    assert not evidence.cash_flows_may_settle


def test_a_source_nobody_follows_claims_nothing(monkeypatch) -> None:
    evidence = Venue(monkeypatch).close()
    assert not complete(evidence)
    assert evidence.wallet_trail is None


def test_an_account_that_does_not_report_a_settled_currency_is_refused(venue, monkeypatch) -> None:
    monkeypatch.setattr(venue, "at_account", lambda _query: {"positions": [], "assets": []})
    with pytest.raises(BinanceVenueLedgerError, match="settled currency"):
        venue.close()


# ---- posted late ---------------------------------------------------------------------


def test_funding_paid_after_the_boundary_belongs_to_the_day_that_began(venue) -> None:
    """Stamped with midnight and paid twenty seconds later; the day closed after one."""
    venue.move("FUNDING_FEE", 1, "-2", LAST)
    venue.posted = {1: LAST + 20_000}
    day = venue.close()
    assert complete(day)
    assert day.fees == []
    following = venue.close(CLOSE, CLOSE + timedelta(days=1))
    assert complete(following)
    assert [row["fee_id"] for row in following.fees] == ["income:1:FUNDING_FEE"]
    assert following.unexplained_rows == ()


def test_funding_paid_after_a_look_is_found_by_the_next_and_only_once(venue) -> None:
    venue.move("FUNDING_FEE", 1, "-2", FIRST + 8 * 3_600_000)
    venue.posted = {1: FIRST + 8 * 3_600_000 + 20_000}
    look = FIRST + 8 * 3_600_000 + 5000
    assert venue.watch(look).late == ()
    seen = venue.watch(look + 60_000)
    assert seen.matched
    assert [(late.row.number, late.transfer) for late in seen.late] == [(1, False)]
    venue.move("REALIZED_PNL", 2, "4", look + 90_000)
    for minute in range(2, 13):
        again = venue.watch(look + minute * 60_000)
        assert (again.matched, again.late) == (True, ())
    assert complete(venue.close())


@pytest.mark.parametrize("posted", [FIRST - 900, FIRST - 497, FIRST + 500])
def test_a_trail_may_begin_while_a_row_is_on_its_way(monkeypatch, posted) -> None:
    """The funding is paid before the first look, between its two reads, or after it."""
    venue = Venue(monkeypatch)
    venue.follow()
    venue.move("FUNDING_FEE", 1, "-2", FIRST - 1000)
    venue.move("REALIZED_PNL", 2, "4", FIRST - 2000)
    venue.posted = {1: posted}
    assert venue.watch(FIRST - 500).matched
    assert venue.watch(FIRST + 60_000).matched
    assert venue.watch(FIRST + 120_000).matched


def test_a_late_row_is_not_named_before_the_balance_is_explained(venue) -> None:
    venue.move("FUNDING_FEE", 1, "-2", FIRST - 1000)
    venue.move("REALIZED_PNL", 2, "4", FIRST + 100)
    venue.posted = {1: FIRST + 200}
    venue.hidden = {2}
    seen = venue.watch(FIRST + 5000)
    assert (seen.matched, seen.late) == (False, ())
    venue.hidden = set()
    assert [late.row.number for late in venue.watch(FIRST + 9000).late] == [1]


def test_a_first_period_also_begins_a_trail_that_knows_what_it_holds(monkeypatch) -> None:
    venue = Venue(monkeypatch)
    venue.follow()
    venue.move("REALIZED_PNL", 1, "4", LAST - 1000)
    venue.close()
    assert venue.kept.trail.readings["USDT"].counted == {("REALIZED_PNL", 1)}
    assert venue.watch(LAST + 60_000).matched


def test_a_transfer_posted_after_its_period_makes_the_next_one_incomplete(venue) -> None:
    venue.move("TRANSFER", 7, "50", LAST - 1)
    venue.posted = {7: LAST + 5000}
    assert complete(venue.close())
    before = venue.kept
    seen = venue.watch(LAST + 60_000)
    assert [(late.row.number, late.transfer) for late in seen.late] == [(7, True)]
    # The runner leaves the balance where it was, for the period close to come across it.
    venue.kept = before
    evidence = venue.close(CLOSE, CLOSE + timedelta(days=1))
    assert not complete(evidence)
    assert not evidence.cash_flows_may_settle
    assert evidence.cash_flows == ()
    assert evidence.unexplained_rows == (
        UnexplainedRow("income_posted_late", "TRANSFER", 7, "USDT"),
    )
    assert complete(venue.close(CLOSE + timedelta(days=1), CLOSE + timedelta(days=2)))


def test_a_row_of_a_currency_nobody_follows_is_named_once(venue) -> None:
    venue.move("COMMISSION", 5, "-0.1", FIRST + 100, asset="BNB")
    assert [row.number for row in venue.watch(FIRST + 5000).unexplained] == [5]
    assert venue.watch(FIRST + 9000).unexplained == ()


# ---- the watch -----------------------------------------------------------------------


def test_the_watch_moves_the_balance_on_and_the_period_still_closes(venue) -> None:
    venue.move("REALIZED_PNL", 1, "4", FIRST + 100)
    since = venue.kept.trail.since_ms
    seen = venue.watch(FIRST + 5000)
    assert seen.matched and not seen.transferred
    assert venue.kept.trail.readings["USDT"].balance == Decimal("1004")
    assert venue.kept.trail.since_ms == since
    evidence = venue.close()
    assert complete(evidence)
    assert len(evidence.fees) == 1


def test_a_transfer_is_noticed_once(venue) -> None:
    venue.move("TRANSFER", 7, "50", FIRST + 100)
    assert venue.watch(FIRST + 5000).transferred
    assert not venue.watch(FIRST + 9000).transferred


def test_a_balance_that_differs_stays_where_it_was_matched(venue) -> None:
    venue.move("TRANSFER", 7, "50", FIRST + 100)
    venue.hidden = {7}
    before = venue.kept
    seen = venue.watch(FIRST + 5000)
    assert seen.differences == {"USDT": Decimal("50")}
    assert not seen.transferred
    assert (seen.wallet, venue.kept) == (before, before)
    assert seen.read_at_ms == FIRST + 5003
    venue.hidden = set()
    assert venue.watch(FIRST + 65_000).transferred


def test_a_transfer_next_to_an_unexplained_difference_is_not_taken_for_it(venue) -> None:
    venue.move("TRANSFER", 7, "50", FIRST + 100)
    venue.move("REALIZED_PNL", 8, "4", FIRST + 100)
    venue.hidden = {8}
    seen = venue.watch(FIRST + 5000)
    assert not seen.matched and not seen.transferred


def test_a_transfer_already_in_the_last_balance_is_not_noticed_again(venue) -> None:
    # Asked at 5001 and answered at 5003: the row is in that balance.
    venue.move("TRANSFER", 7, "50", FIRST + 5002)
    assert venue.watch(FIRST + 5000).transferred
    assert not venue.watch(FIRST + 9000).transferred


def test_a_transfer_the_balance_does_not_hold_yet_is_noticed_by_the_next_look(venue) -> None:
    # The balance is of 5002 and its answer of 5003.
    venue.move("TRANSFER", 7, "50", FIRST + 5003)
    seen = venue.watch(FIRST + 5000)
    assert seen.matched and not seen.transferred
    assert venue.watch(FIRST + 9000).transferred


def test_every_currency_has_to_match(monkeypatch) -> None:
    venue = Venue(monkeypatch, pairs=("BTC-USDC", "BTC-USDT"))
    venue.follow()
    venue.watch(FIRST - 1000)
    venue.move("REALIZED_PNL", 1, "4", FIRST + 100, asset="USDC", symbol="BTCUSDC")
    venue.hidden = {1}
    seen = venue.watch(FIRST + 5000)
    assert seen.differences == {"USDC": Decimal("4")}
    assert seen.wallet.trail.readings["USDT"].asked_ms < FIRST
    venue.hidden = set()
    assert venue.watch(FIRST + 9000).matched
    assert complete(venue.close())


def test_a_balance_of_other_currencies_continues_nothing(venue, monkeypatch) -> None:
    other = Venue(monkeypatch, pairs=("BTC-USDC", "BTC-USDT"))
    other.kept = venue.kept
    other.follow()
    seen = other.watch(FIRST + 5000)
    assert seen.matched
    assert set(seen.wallet.trail.readings) == {"USDC", "USDT"}
    assert seen.wallet.trail.since_ms > FIRST


def test_rows_that_cannot_be_explained_are_named(venue) -> None:
    venue.move("REFERRAL_KICKBACK", 5, "0.1", FIRST + 100)
    venue.move("SOMETHING_NEW", 6, "0.1", FIRST + 100)
    seen = venue.watch(FIRST + 5000)
    assert seen.matched
    assert {(row.reason, row.kind, row.number) for row in seen.unexplained} == {
        ("income_kind_not_carried", "REFERRAL_KICKBACK", 5),
        ("income_kind_unknown", "SOMETHING_NEW", 6),
    }
    assert venue.watch(FIRST + 9000).unexplained == ()


def test_a_balance_from_before_the_history_starts_a_new_trail(venue) -> None:
    venue.requests.clear()
    seen = venue.watch(FIRST - 1000 + 90 * DAY)
    assert seen.matched
    assert seen.wallet.trail.since_ms > FIRST
    # Only what may already be in the balance is asked for, before the balance is.
    asked = [(path, query) for _host, path, query in venue.requests]
    ((place, query),) = [
        (place, query) for place, (path, query) in enumerate(asked) if path.endswith("/income")
    ]
    assert place < [path.endswith("/account") for path, _query in asked].index(True)
    assert int(query["endTime"]) - int(query["startTime"]) == LATE_POST_MS


def test_the_wallet_reads_need_an_account(monkeypatch) -> None:
    import asyncio

    assert asyncio.run(Venue(monkeypatch).source.observe_wallet()) is None
    from custos.engines.nautilus.binance_cash_ledger import collect_cash_movements, observe_wallet

    unnamed = Venue(monkeypatch, uid=None).source
    with pytest.raises(VenueLedgerError):
        observe_wallet(unnamed, None)
    with pytest.raises(VenueLedgerError):
        collect_cash_movements(unnamed, None, from_ms=1, observed_ms=2)
