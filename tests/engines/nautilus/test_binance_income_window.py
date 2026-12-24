"""Which income a period holds, and when its cash flows may be called complete."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from custos.engines.nautilus import binance_income_window as window_module
from custos.engines.nautilus.binance_income_window import (
    BalanceTrail,
    Shortfall,
    WalletReading,
    already_counting,
    check_balance,
    income_row,
    income_rows,
    judge_cash_flows,
    partition_income,
    read_income,
    rows_within,
)
from custos.engines.nautilus.binance_ledger import BinanceVenueLedgerError, BinanceVenueLedgerSource
from custos.engines.nautilus.ledger_http import VenueLedgerError

SYMBOLS = frozenset({"BTCUSDT"})
USDT = frozenset({"USDT"})


def raw(kind, number, amount, time, *, symbol=None, asset="USDT"):
    if symbol is None:
        symbol = "" if kind == "TRANSFER" else "BTCUSDT"
    return {
        "symbol": symbol,
        "incomeType": kind,
        "income": amount,
        "asset": asset,
        "info": kind,
        "time": time,
        "tranId": number,
        "tradeId": "",
    }


# How far before the last reading income has to be read, to find what was posted late.
BACK = window_module.LATE_POST_MS


def rows(*values):
    return income_rows(raw(*value) for value in values)


# ---- rows ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("income", 1.5),
        ("income", "NaN"),
        ("income", "1e3"),
        ("income", ""),
        ("income", None),
        ("income", "1" * 21),
        ("time", "x"),
        ("time", -1),
        ("time", True),
        ("tranId", None),
        ("incomeType", ""),
        ("incomeType", "transfer"),
        ("incomeType", "TRANS FER"),
        ("asset", None),
        ("asset", ""),
        ("asset", "U\nS"),
        ("symbol", 7),
        ("symbol", ["BTCUSDT"]),
    ],
)
def test_a_malformed_row_is_refused(field, value) -> None:
    with pytest.raises(VenueLedgerError):
        income_row({**raw("TRANSFER", 1, "5", 10), field: value})


def test_a_symbol_need_not_be_ascii() -> None:
    row = income_row(raw("FUNDING_FEE", 1, "5", 10, symbol="\u5e01USDT"))
    found = partition_income([row], symbols=SYMBOLS, currencies=USDT)
    assert found.unexplained == ((Shortfall.OTHER_SYMBOL, row),)


def test_a_repeated_row_counts_once_and_one_id_with_two_contents_is_refused() -> None:
    twice = raw("FUNDING_FEE", 1, "5", 10)
    assert len(income_rows([twice, dict(twice)])) == 1
    # The number is unique only within its kind.
    assert len(rows(("FUNDING_FEE", 1, "5", 10), ("COMMISSION", 1, "-5", 10))) == 2
    with pytest.raises(VenueLedgerError):
        income_rows([twice, {**twice, "income": "6"}])


# ---- reading -------------------------------------------------------------------------


class Venue:
    """Answers a span with at most a page; which rows and in what order is the case."""

    def __init__(self, times, *, latest=False, reverse=False) -> None:
        self.stored = [raw("FUNDING_FEE", i, "1", at) for i, at in enumerate(times)]
        self.latest, self.reverse = latest, reverse
        self.asked = []

    def __call__(self, query):
        self.asked.append((query["startTime"], query["endTime"]))
        found = [r for r in self.stored if query["startTime"] <= r["time"] <= query["endTime"]]
        if self.reverse:
            found.reverse()
        return found[-query["limit"] :] if self.latest else found[: query["limit"]]


def test_reading_walks_past_a_full_page_and_skips_nothing_at_its_edge(monkeypatch) -> None:
    monkeypatch.setattr(window_module, "INCOME_PAGE_SIZE", 4)
    # Three rows share the instant the first page ends in, and it holds two of them.
    venue = Venue([10, 11, 12, 12, 12, 13, 14])

    assert list(read_income(venue, 9, 14)) == venue.stored
    # Each full page is followed by a question about everything up to its first row.
    assert venue.asked == [(9, 14), (9, 10), (12, 14), (12, 12), (13, 14)]


def test_reading_asks_once_for_a_span_that_fits_and_keeps_both_ends() -> None:
    venue = Venue([9, 10, 20, 21])
    assert [row["time"] for row in read_income(venue, 10, 20)] == [10, 20]
    assert venue.asked == [(10, 20)]


@pytest.mark.parametrize(
    ("times", "case", "why"),
    [
        ([12, 12, 12, 12], {}, "one instant"),
        ([10, 11, 12, 13], {"reverse": True}, "time order"),
        # Answered with the latest rows: one earlier is missing from the page.
        ([10, 11, 12, 13], {"latest": True}, "earliest"),
        # The page was cut inside its first instant.
        ([11, 11, 12, 13], {"latest": True}, "earliest"),
    ],
)
def test_reading_refuses_a_full_page_that_cannot_be_walked(monkeypatch, times, case, why) -> None:
    monkeypatch.setattr(window_module, "INCOME_PAGE_SIZE", 3)
    start = times[0] if why == "one instant" else 10
    with pytest.raises(VenueLedgerError, match=why):
        read_income(Venue(times, **case), start, 14)


def test_reading_refuses_answers_that_break_the_question(monkeypatch) -> None:
    monkeypatch.setattr(window_module, "INCOME_PAGE_SIZE", 3)
    for wrong in (9, 15):
        with pytest.raises(VenueLedgerError, match="escaped"):
            read_income(lambda query, at=wrong: [raw("FUNDING_FEE", 1, "1", at)], 10, 14)
    with pytest.raises(VenueLedgerError, match="page size"):
        read_income(lambda query: [raw("FUNDING_FEE", i, "1", 11) for i in range(4)], 10, 14)
    with pytest.raises(VenueLedgerError, match="ordered"):
        read_income(Venue([]), 14, 10)

    answers = iter(["1", "2"])

    def changing(query):
        value = next(answers)
        rows_ = [raw("FUNDING_FEE", i, value, 10 + i) for i in range(3)]
        return [row for row in rows_ if row["time"] <= query["endTime"]]

    with pytest.raises(VenueLedgerError, match="changed"):
        read_income(changing, 10, 14)
    monkeypatch.setattr(window_module, "MAX_INCOME_PAGES", 2)
    with pytest.raises(VenueLedgerError, match="bounded"):
        read_income(Venue(range(10, 22)), 10, 30)


def ledger_source() -> BinanceVenueLedgerSource:
    return BinanceVenueLedgerSource(
        spec={"trading_mode": "live", "connector": "binance_perpetual", "pairs": ["BTC-USDT"]},
        credential={"api_key": "k", "api_secret": "s"},
    )


def test_the_ledger_reads_its_income_this_way(monkeypatch) -> None:
    """More rows than a page, no page parameter, both ends included."""
    monkeypatch.setattr(window_module, "INCOME_PAGE_SIZE", 4)
    start = datetime(2026, 10, 1, tzinfo=UTC)
    first = int(start.timestamp() * 1000)
    venue = Venue([first - 1, first, first + 1, first + 2, first + 3, first + 999, first + 1000])
    source = ledger_source()

    def signed_get(path, query):
        assert (path, set(query)) == ("/fapi/v1/income", {"startTime", "endTime", "limit"})
        return venue(query)

    monkeypatch.setattr(
        BinanceVenueLedgerSource, "_signed_get", lambda self, path, query: signed_get(path, query)
    )
    assert source._income_history(first, first + 999) == venue.stored[1:-1]

    venue.latest = True
    with pytest.raises(BinanceVenueLedgerError, match="earliest"):
        source._income_history(first, first + 999)


def test_a_collection_reads_income_up_to_what_it_says_it_observed(monkeypatch) -> None:
    """Rows after the close are read, and stay out of what is reported for the period."""
    start = datetime(2026, 10, 1, tzinfo=UTC)
    close = start + timedelta(days=1)
    close_ms = int(close.timestamp() * 1000)
    observed_ms = close_ms + 4000
    venue = Venue([close_ms - 1, close_ms, close_ms + 3000, observed_ms, observed_ms + 1])
    # The close is checked first; the venue's clock then moves on with every reading.
    clock = iter([close_ms + 1000, observed_ms])

    def signed_get(self, path, query):
        if path == "/fapi/v1/income":
            return venue(query)
        if path == "/fapi/v3/account":
            amounts = {"walletBalance": "9", "marginBalance": "9", "availableBalance": "9"}
            return {"positions": [], "assets": [{"asset": "USDT", **amounts}]}
        return []

    monkeypatch.setattr(BinanceVenueLedgerSource, "_signed_get", signed_get)
    monkeypatch.setattr(BinanceVenueLedgerSource, "_server_time_ms", lambda self: next(clock))

    evidence = ledger_source()._collect(start, close, include_wallet=True)

    assert venue.asked == [(int(start.timestamp() * 1000), observed_ms)]
    assert evidence.observed_through == close + timedelta(seconds=4)
    assert [row["fee_id"] for row in evidence.fees] == ["income:0:FUNDING_FEE"]
    assert evidence.wallet_ledger is not None
    assert [row["venue_id"] for row in evidence.wallet_ledger.movements] == ["FUNDING_FEE:0"]
    assert evidence.completeness["cash_flows_complete"] is False


# ---- partition -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "place"),
    [
        (("REALIZED_PNL", 1, "5", 10), "economic"),
        (("FUNDING_FEE", 1, "-5", 10), "economic"),
        (("COMMISSION", 1, "-5", 10), "economic"),
        (("INSURANCE_CLEAR", 1, "-5", 10), "economic"),
        (("TRANSFER", 1, "-5", 10), "transfers"),
        (("REFERRAL_KICKBACK", 1, "0", 10), "without_effect"),
        (("FUNDING_FEE", 1, "0.00000000", 10), "without_effect"),
        (("REFERRAL_KICKBACK", 1, "0.01", 10), Shortfall.UNCARRIED_KIND),
        (("COMMISSION_REBATE", 1, "0.01", 10), Shortfall.UNCARRIED_KIND),
        (("API_REBATE", 1, "0.01", 10), Shortfall.UNCARRIED_KIND),
        (("WELCOME_BONUS", 1, "0.01", 10), Shortfall.UNCARRIED_KIND),
        (("SOMETHING_NEW", 1, "0.01", 10), Shortfall.UNKNOWN_KIND),
        # What an unknown kind means at zero is unknown too.
        (("SOMETHING_NEW", 1, "0", 10), Shortfall.UNKNOWN_KIND),
        (("INTERNAL_TRANSFER", 1, "5", 10), Shortfall.UNKNOWN_KIND),
    ],
)
def test_every_row_has_exactly_one_place(value, place) -> None:
    (row,) = rows(value)
    found = partition_income([row], symbols=SYMBOLS, currencies=USDT)
    places = {
        "economic": found.economic,
        "transfers": found.transfers,
        "without_effect": found.without_effect,
        **{reason: (row,) for reason, _ in found.unexplained},
    }
    assert [name for name, held in places.items() if held] == [place]


def test_another_symbol_or_currency_is_not_dropped() -> None:
    found = partition_income(
        income_rows(
            [
                raw("REALIZED_PNL", 1, "5", 10, symbol="ETHUSDT"),
                raw("FUNDING_FEE", 2, "5", 10, symbol=""),
                raw("COMMISSION", 3, "-1", 10, asset="BNB"),
                raw("TRANSFER", 4, "1", 10, asset="BNB"),
                raw("INSURANCE_CLEAR", 5, "-1", 10, symbol=""),
            ]
        ),
        symbols=SYMBOLS,
        currencies=USDT,
    )
    assert {(reason, row.tran_id) for reason, row in found.unexplained} == {
        (Shortfall.OTHER_SYMBOL, 1),
        (Shortfall.OTHER_SYMBOL, 2),
        (Shortfall.OTHER_CURRENCY, 3),
        (Shortfall.OTHER_CURRENCY, 4),
    }
    assert [row.tran_id for row in found.economic] == [5]


def test_the_ledger_reports_each_economic_row_once_and_no_transfer() -> None:
    """The income fee rows and the partition agree on what is economic, less commission."""
    raws = [
        raw("REALIZED_PNL", 1, "5", 10),
        raw("FUNDING_FEE", 2, "-1", 11),
        raw("INSURANCE_CLEAR", 3, "-1", 12),
        raw("COMMISSION", 4, "-0.1", 13),
        raw("TRANSFER", 5, "100", 14),
        raw("REFERRAL_KICKBACK", 6, "1", 15),
    ]
    source = ledger_source()
    partition = partition_income(income_rows(raws), symbols=SYMBOLS, currencies=USDT)
    assert {row["fee_id"] for row in source._income_fee_rows(raws)} == {
        f"income:{row.tran_id}:{row.kind}" for row in partition.economic if row.kind != "COMMISSION"
    }


# ---- balance -------------------------------------------------------------------------


def reading(balance, asked, answered=None):
    return WalletReading(Decimal(balance), asked, asked + 2 if answered is None else answered)


def test_a_balance_is_explained_by_the_rows_between_its_readings() -> None:
    income = rows(
        ("FUNDING_FEE", 1, "7", 50),
        ("REALIZED_PNL", 2, "5", 110),
        ("COMMISSION", 3, "-0.5", 110),
        ("TRANSFER", 4, "-20", 150),
        ("FUNDING_FEE", 5, "9", 300),
    )
    held = frozenset({("FUNDING_FEE", 1)})
    earlier = replace(reading("100", 100), counted=held)
    check = check_balance(earlier, reading("84.5", 200), income, currency="USDT")
    assert check.agrees
    assert check.difference == 0
    # What a caller waiting for one transfer looks at.
    assert [row.tran_id for row in check.rows if row.kind == "TRANSFER"] == [4]
    assert {row.tran_id for row in check.rows} == {2, 3, 4}
    assert check.late == ()
    assert {number for _kind, number in check.reading.counted} == {1, 2, 3, 4}


HOUR = 3_600_000


@pytest.mark.parametrize("first", [True, False])
def test_a_row_stamped_before_a_reading_and_posted_after_it_is_counted(first) -> None:
    """Funding is stamped with the hour and paid a little later."""
    earlier = reading("100", HOUR + 5)
    income = rows(("FUNDING_FEE", 1, "-3", HOUR), ("REALIZED_PNL", 2, "5", HOUR + 50))
    later = reading("102", HOUR + 90)
    check = check_balance(earlier, later, income, currency="USDT", first=first)
    assert check.agrees
    assert [row.tran_id for row in check.rows] == [1, 2]
    assert [row.tran_id for row in check.late] == [1]
    # Once it is counted it is not counted again.
    following = check_balance(check.reading, reading("102", HOUR + 200), income, currency="USDT")
    assert following.agrees
    assert (following.rows, following.late) == ((), ())


def test_only_the_reading_that_began_a_trail_may_already_hold_a_late_row() -> None:
    income = rows(("FUNDING_FEE", 1, "-3", HOUR))
    earlier, later = reading("100", HOUR + 5), reading("100", HOUR + 90)
    check = check_balance(earlier, later, income, currency="USDT")
    assert (check.agrees, check.difference) == (False, Decimal("3"))
    begun = check_balance(earlier, later, income, currency="USDT", first=True)
    assert begun.agrees
    assert (begun.rows, begun.late) == ((), ())
    assert begun.reading.counted == {("FUNDING_FEE", 1)}


def test_a_row_later_than_ten_minutes_is_not_looked_for() -> None:
    earlier, later = reading("100", HOUR), reading("103", HOUR + 90)
    for at, agrees in [(HOUR - BACK, True), (HOUR - BACK - 1, False)]:
        income = rows(("FUNDING_FEE", 1, "3", at))
        assert check_balance(earlier, later, income, currency="USDT").agrees is agrees
    held = rows(("FUNDING_FEE", 1, "0", HOUR - BACK), ("FUNDING_FEE", 2, "0", HOUR - BACK - 1))
    check = check_balance(reading("1", HOUR - 90), reading("1", HOUR), held, currency="USDT")
    assert check.reading.counted == {("FUNDING_FEE", 1)}


def test_a_row_the_later_reading_does_not_hold_yet_is_left_for_the_next() -> None:
    """Posted between the balance and the income: the balance goes on differing until then."""
    income = rows(("FUNDING_FEE", 1, "3", 201), ("FUNDING_FEE", 2, "4", 202))
    check = check_balance(reading("100", 100), reading("103", 200), income, currency="USDT")
    assert check.agrees
    assert check.reading.counted == {("FUNDING_FEE", 1)}
    following = check_balance(check.reading, reading("107", 300), income, currency="USDT")
    assert following.agrees
    assert [row.tran_id for row in following.rows] == [2]


def test_a_trail_begins_with_the_rows_shown_before_its_balance_was_asked_for() -> None:
    shown = income_rows(
        [
            raw("FUNDING_FEE", 1, "1", HOUR - BACK - 1),
            raw("FUNDING_FEE", 2, "1", HOUR - BACK),
            raw("FUNDING_FEE", 3, "1", HOUR - 1),
            raw("FUNDING_FEE", 4, "1", HOUR),
            raw("FUNDING_FEE", 5, "1", HOUR - 1, asset="USDC"),
        ]
    )
    begun = already_counting(reading("100", HOUR), "USDT", shown)
    assert begun == replace(
        reading("100", HOUR), counted=frozenset({("FUNDING_FEE", 2), ("FUNDING_FEE", 3)})
    )


def test_a_missing_row_shows_as_its_amount() -> None:
    income = rows(("REALIZED_PNL", 2, "5", 110))
    check = check_balance(reading("100", 100), reading("85", 200), income, currency="USDT")
    assert (check.agrees, check.difference) == (False, Decimal("-20"))


def test_another_currency_explains_nothing() -> None:
    income = income_rows([raw("TRANSFER", 1, "5", 110, asset="USDC")])
    assert not check_balance(
        reading("100", 100), reading("105", 200), income, currency="USDT"
    ).agrees


@pytest.mark.parametrize("already_in_it", [True, False])
@pytest.mark.parametrize("side", ["earlier", "later"])
def test_a_row_during_a_reading_may_fall_on_either_side_of_it(side, already_in_it) -> None:
    at = 101 if side == "earlier" else 201
    income = rows(("FUNDING_FEE", 1, "3", at))
    counted = (side == "later") == already_in_it
    later = "103" if counted else "100"
    check = check_balance(reading("100", 100), reading(later, 200), income, currency="USDT")
    assert check.agrees
    assert len(check.rows) == (1 if counted else 0)


@pytest.mark.parametrize("at", [100, 102, 200, 202])
def test_the_ends_of_a_reading_belong_to_it(at) -> None:
    income = rows(("FUNDING_FEE", 1, "3", at))
    for later in ("100", "103"):
        assert check_balance(
            reading("100", 100), reading(later, 200), income, currency="USDT"
        ).agrees


def test_rows_during_a_reading_are_split_in_time_order_only() -> None:
    income = rows(("FUNDING_FEE", 1, "3", 201), ("FUNDING_FEE", 2, "4", 202))
    earlier = reading("100", 100)
    for balance, agrees in [("100", True), ("103", True), ("107", True), ("104", False)]:
        assert (
            check_balance(earlier, reading(balance, 200), income, currency="USDT").agrees is agrees
        )
    # The two rows of one trade are posted in one instant and are not taken apart.
    pair = rows(("REALIZED_PNL", 1, "3", 201), ("COMMISSION", 2, "-1", 201))
    assert check_balance(earlier, reading("102", 200), pair, currency="USDT").agrees
    assert not check_balance(earlier, reading("103", 200), pair, currency="USDT").agrees


def test_sums_are_exact_at_the_widest_amounts() -> None:
    income = rows(
        ("REALIZED_PNL", 1, "9" * 20, 110), ("COMMISSION", 2, "-0.000000000000000001", 120)
    )
    total = "9" * 19 + "8." + "9" * 18
    assert check_balance(reading("0", 100), reading(total, 200), income, currency="USDT").agrees
    off = check_balance(
        reading("0", 100), reading("9" * 20 + "." + "0" * 18, 200), income, currency="USDT"
    )
    assert (off.agrees, off.difference) == (False, Decimal("0.000000000000000001"))


def test_readings_must_be_ordered_and_well_formed() -> None:
    with pytest.raises(VenueLedgerError):
        check_balance(reading("1", 100), reading("1", 102), (), currency="USDT")
    for bad in [("NaN", 1, 2), ("1", 2, 1), ("1", -1, 2), ("1E+30", 1, 2), ("1E-19", 1, 2)]:
        with pytest.raises(ValueError):
            WalletReading(Decimal(bad[0]), bad[1], bad[2])


# ---- the verdict ---------------------------------------------------------------------

DAY = 86_400_000
START, END = 200 * DAY, 201 * DAY


def judge(income=(), **changes):
    """A day with one funding fee, matched by the balance; ``changes`` break one thing."""
    income = income or rows(("FUNDING_FEE", 1, "5", START + 100))
    values = {
        "window_ms": (START, END),
        "read_ms": (START - BACK, END + 2000),
        "income": income,
        "symbols": SYMBOLS,
        "currencies": USDT,
        "mapped_transfers": frozenset(),
        "transfer_shortfalls": (),
        "trail": BalanceTrail(START - 10 * DAY, {"USDT": reading("100", START + 10)}),
        "later": {"USDT": reading("105", END + 10)},
        **changes,
    }
    return judge_cash_flows(**values)


def test_a_day_that_is_all_explained_is_complete() -> None:
    verdict = judge()
    assert verdict.complete
    assert not verdict.reading_again_may_help
    assert verdict.trail == BalanceTrail(START - 10 * DAY, {"USDT": reading("105", END + 10)})
    assert [row.tran_id for row in verdict.partition.economic] == [1]


def test_a_day_with_no_rows_is_complete_when_the_balance_stood_still() -> None:
    quiet = rows(("FUNDING_FEE", 1, "5", END + 1500))
    assert judge(quiet, later={"USDT": reading("100", END + 10)}).complete


FUNDING = ("FUNDING_FEE", 1, "5", START + 100)


@pytest.mark.parametrize(
    ("reason", "changes"),
    [
        (
            Shortfall.UNKNOWN_KIND,
            {
                "income": rows(FUNDING, ("SOMETHING_NEW", 2, "1", START + 200)),
                "later": {"USDT": reading("106", END + 10)},
            },
        ),
        (
            Shortfall.UNCARRIED_KIND,
            {
                "income": rows(FUNDING, ("REFERRAL_KICKBACK", 2, "1", START + 200)),
                "later": {"USDT": reading("106", END + 10)},
            },
        ),
        (
            Shortfall.OTHER_SYMBOL,
            {
                "income": income_rows(
                    [raw(*FUNDING), raw("FUNDING_FEE", 2, "1", START + 200, symbol="ETHUSDT")]
                ),
                "later": {"USDT": reading("106", END + 10)},
            },
        ),
        (
            Shortfall.OTHER_CURRENCY,
            {
                "income": income_rows(
                    [raw(*FUNDING), raw("COMMISSION", 2, "-1", START + 200, asset="BNB")]
                )
            },
        ),
        (
            Shortfall.TRANSFER_UNMATCHED,
            {
                "income": rows(FUNDING, ("TRANSFER", 2, "10", START + 200)),
                "later": {"USDT": reading("115", END + 10)},
            },
        ),
        (Shortfall.TRANSFER_PENDING, {"transfer_shortfalls": {Shortfall.TRANSFER_PENDING}}),
        (Shortfall.BALANCE_DIFFERS, {"later": {"USDT": reading("105.00000001", END + 10)}}),
        (Shortfall.NO_EARLIER_BALANCE, {"trail": None}),
        (
            Shortfall.NO_EARLIER_BALANCE,
            {"trail": BalanceTrail(START + 1, {"USDT": reading("100", START + 10)})},
        ),
        (
            Shortfall.NO_EARLIER_BALANCE,
            {"trail": BalanceTrail(START, {"USDC": reading("100", START + 10)})},
        ),
        # Read from too late, for the window and for the trail.
        (Shortfall.INCOME_NOT_COVERED, {"read_ms": (START + 1, END + 2000)}),
        (
            Shortfall.INCOME_NOT_COVERED,
            {
                "trail": BalanceTrail(START - DAY, {"USDT": reading("100", START - 500)}),
                "read_ms": (START - 499 - BACK, END + 2000),
            },
        ),
        # Read up to before the balance was answered.
        (Shortfall.INCOME_NOT_COVERED, {"read_ms": (START - BACK, END + 11)}),
        # The balance was asked for before the window closed.
        (Shortfall.INCOME_NOT_COVERED, {"later": {"USDT": reading("105", END - 1)}}),
        (
            Shortfall.HISTORY_EXPIRED,
            {
                "trail": BalanceTrail(1, {"USDT": reading("100", END + BACK - 89 * DAY)}),
                "read_ms": (0, END + 2000),
            },
        ),
    ],
)
def test_each_shortfall_alone_makes_the_day_incomplete(reason, changes) -> None:
    verdict = judge(**changes)
    assert verdict.shortfalls == (reason,)
    assert not verdict.complete
    assert verdict.reading_again_may_help is reason.settles_itself


def test_the_edges_that_are_still_covered() -> None:
    assert judge(read_ms=(START + 10 - BACK, END + 12)).complete
    assert judge(later={"USDT": reading("105", END)}).complete
    assert judge(trail=BalanceTrail(START, {"USDT": reading("100", START + 10)})).complete
    oldest = {"USDT": reading("100", END + 12 + BACK - 89 * DAY)}
    assert judge(trail=BalanceTrail(1, oldest), read_ms=(0, END + 2000)).complete


def test_a_mapped_transfer_leaves_the_day_complete() -> None:
    income = rows(FUNDING, ("TRANSFER", 2, "10", START + 200))
    verdict = judge(
        income,
        later={"USDT": reading("115", END + 10)},
        mapped_transfers=frozenset({("TRANSFER", 2)}),
    )
    assert verdict.complete


def test_rows_outside_the_window_are_not_its_shortfall_but_do_explain_the_balance() -> None:
    income = rows(FUNDING, ("SOMETHING_NEW", 2, "1", END))
    assert judge(income, later={"USDT": reading("106", END + 10)}).complete
    assert judge(income).shortfalls == (Shortfall.BALANCE_DIFFERS,)
    assert [r.tran_id for r in rows_within(income, (START + 100, END))] == [1]


def test_one_reason_that_will_not_pass_stops_the_retries() -> None:
    verdict = judge(trail=None, transfer_shortfalls=[Shortfall.TRANSFER_PENDING])
    assert set(verdict.shortfalls) == {Shortfall.TRANSFER_PENDING, Shortfall.NO_EARLIER_BALANCE}
    assert not verdict.reading_again_may_help


def test_a_late_row_is_made_up_for_by_the_next_judgement() -> None:
    """Also across a stop: the funding settled while nobody read is found and matched."""
    late = ("FUNDING_FEE", 2, "-1", END - 5)
    first = judge(later={"USDT": reading("104", END + 10)})
    assert first.shortfalls == (Shortfall.BALANCE_DIFFERS,)
    assert first.trail.readings == {"USDT": reading("100", START + 10)}

    second = judge(
        rows(FUNDING, late),
        window_ms=(START, END + DAY),
        read_ms=(START - BACK, END + DAY + 2000),
        trail=first.trail,
        later={"USDT": reading("104", END + DAY + 10)},
    )
    assert second.complete
    assert {row.tran_id for row in second.partition.economic} == {1, 2}
    assert not second.partition.transfers


def test_a_day_read_from_too_late_says_so_with_nothing_to_compare_with_either() -> None:
    assert judge(trail=None, read_ms=(START + 1, END + 2000)).shortfalls == (
        Shortfall.INCOME_NOT_COVERED,
        Shortfall.NO_EARLIER_BALANCE,
    )


def test_a_day_that_began_the_trail_is_incomplete_and_the_next_one_is_not() -> None:
    first = judge(trail=None)
    assert first.shortfalls == (Shortfall.NO_EARLIER_BALANCE,)
    assert first.trail.since_ms == END + 12
    # Still inside the day the trail began in, so that day leaves a hole.
    second = judge(
        rows(("FUNDING_FEE", 3, "1", END + DAY)),
        window_ms=(END, END + DAY),
        read_ms=(END - BACK, END + DAY + 2000),
        trail=first.trail,
        later={"USDT": reading("106", END + DAY + 10)},
    )
    assert second.shortfalls == (Shortfall.NO_EARLIER_BALANCE,)
    third = judge(
        rows(("FUNDING_FEE", 3, "1", END + DAY)),
        window_ms=(END + DAY, END + 2 * DAY),
        read_ms=(END - BACK, END + 2 * DAY + 2000),
        trail=second.trail,
        later={"USDT": reading("106", END + 2 * DAY + 10)},
    )
    assert third.complete


def test_the_trail_moves_past_a_day_that_only_a_person_can_explain() -> None:
    income = rows(FUNDING, ("REFERRAL_KICKBACK", 2, "1", START + 200))
    verdict = judge(income, later={"USDT": reading("106", END + 10)})
    assert verdict.trail.readings == {"USDT": reading("106", END + 10)}


@pytest.mark.parametrize(
    ("kind", "at", "shortfalls", "missed"),
    [
        ("TRANSFER", START - 1, (Shortfall.POSTED_LATE,), [2]),
        ("FUNDING_FEE", START - 1, (), [2]),
        ("FUNDING_FEE", START, (), []),
    ],
)
def test_a_row_posted_after_its_period_went_out_is_named(kind, at, shortfalls, missed) -> None:
    """Fees are compared by the wallet's value; a transfer has nothing else to show it."""
    income = rows(FUNDING, (kind, 2, "10", at))
    verdict = judge(income, later={"USDT": reading("115", END + 10)})
    assert verdict.shortfalls == shortfalls
    assert [row.tran_id for row in verdict.missed] == missed
    # Said once: the balance moved on.
    assert verdict.trail.readings["USDT"].balance == Decimal("115")
    assert not verdict.reading_again_may_help


def test_a_late_row_the_balance_does_not_hold_leaves_a_difference() -> None:
    """Shown in the income before it is in the balance. Counted now, it would be lost."""
    income = rows(FUNDING, ("FUNDING_FEE", 2, "10", START + 5))
    verdict = judge(income)
    assert verdict.shortfalls == (Shortfall.BALANCE_DIFFERS,)
    assert verdict.trail.readings["USDT"].balance == Decimal("100")
    assert judge(income, later={"USDT": reading("115", END + 10)}).complete


def test_a_row_is_not_called_missed_while_the_balance_differs() -> None:
    income = rows(FUNDING, ("TRANSFER", 2, "10", START - 1))
    verdict = judge(income, later={"USDT": reading("116", END + 10)})
    assert verdict.shortfalls == (Shortfall.BALANCE_DIFFERS,)
    assert verdict.missed == ()


def test_the_trail_stays_where_the_rows_were_not_all_read() -> None:
    for changes in ({"read_ms": (START + 1, END + 2000)}, {"read_ms": (START, END + 11)}):
        assert judge(**changes).trail.readings == {"USDT": reading("100", START + 10)}


def test_every_settled_currency_needs_a_balance() -> None:
    with pytest.raises(VenueLedgerError):
        judge(later={})
    with pytest.raises(VenueLedgerError):
        judge(currencies=frozenset({"USDT", "USDC"}))
    with pytest.raises(VenueLedgerError):
        judge(window_ms=(END, START))


def test_one_currency_out_of_two_that_differs_is_enough() -> None:
    both = frozenset({"USDT", "USDC"})
    trail = BalanceTrail(START, {c: reading("100", START + 10) for c in sorted(both)})
    later = {"USDT": reading("105", END + 10), "USDC": reading("101", END + 10)}
    verdict = judge(currencies=both, trail=trail, later=later)
    assert verdict.shortfalls == (Shortfall.BALANCE_DIFFERS,)
    assert verdict.trail == trail
