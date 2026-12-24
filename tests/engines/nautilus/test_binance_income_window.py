"""Which income a period holds, and when its cash flows may be called complete."""

from __future__ import annotations

from decimal import Decimal

import pytest

from custos.engines.nautilus import binance_income_window as window_module
from custos.engines.nautilus.binance_income_window import (
    BalanceTrail,
    Shortfall,
    WalletReading,
    check_balance,
    income_row,
    income_rows,
    judge_cash_flows,
    partition_income,
    read_income,
    rows_within,
)
from custos.engines.nautilus.binance_ledger import BinanceVenueLedgerSource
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
        ("symbol", 7),
    ],
)
def test_a_malformed_row_is_refused(field, value) -> None:
    with pytest.raises(VenueLedgerError):
        income_row({**raw("TRANSFER", 1, "5", 10), field: value})


def test_a_repeated_row_counts_once_and_one_id_with_two_contents_is_refused() -> None:
    twice = raw("FUNDING_FEE", 1, "5", 10)
    assert len(income_rows([twice, dict(twice)])) == 1
    # The number is unique only within its kind.
    assert len(rows(("FUNDING_FEE", 1, "5", 10), ("COMMISSION", 1, "-5", 10))) == 2
    with pytest.raises(VenueLedgerError):
        income_rows([twice, {**twice, "income": "6"}])


# ---- reading -------------------------------------------------------------------------


class Venue:
    """Answers like the documentation says: a span, at most a page, oldest first."""

    def __init__(self, stored, *, order=1) -> None:
        self.stored = sorted(stored, key=lambda row: row["time"] * order)
        self.asked = []

    def __call__(self, query):
        self.asked.append(dict(query))
        found = [r for r in self.stored if query["startTime"] <= r["time"] <= query["endTime"]]
        return found[: query["limit"]]


def test_reading_walks_past_a_full_page_and_skips_nothing_at_its_edge(monkeypatch) -> None:
    monkeypatch.setattr(window_module, "INCOME_PAGE_SIZE", 4)
    # Three rows share the instant the first page ends in, and it holds two of them.
    times = [10, 11, 12, 12, 12, 13, 14]
    venue = Venue([raw("FUNDING_FEE", i, "1", at) for i, at in enumerate(times)])

    found = read_income(venue, 10, 14)

    assert [row.occurred_ms for row in found] == times
    assert [query["startTime"] for query in venue.asked] == [10, 12, 13]


def test_reading_asks_for_the_whole_span_and_keeps_both_ends() -> None:
    venue = Venue([raw("FUNDING_FEE", i, "1", at) for i, at in enumerate([9, 10, 20, 21])])
    assert [row.occurred_ms for row in read_income(venue, 10, 20)] == [10, 20]
    assert venue.asked == [{"startTime": 10, "endTime": 20, "limit": 1000}]


def test_reading_refuses_what_it_cannot_walk(monkeypatch) -> None:
    monkeypatch.setattr(window_module, "INCOME_PAGE_SIZE", 3)
    crowd = Venue([raw("FUNDING_FEE", i, "1", 12) for i in range(4)])
    with pytest.raises(VenueLedgerError, match="one instant"):
        read_income(crowd, 10, 14)
    newest_first = Venue([raw("FUNDING_FEE", i, "1", 10 + i) for i in range(4)], order=-1)
    with pytest.raises(VenueLedgerError, match="time order"):
        read_income(newest_first, 10, 14)
    with pytest.raises(VenueLedgerError, match="escaped"):
        read_income(lambda query: [raw("FUNDING_FEE", 1, "1", 9)], 10, 14)
    with pytest.raises(VenueLedgerError, match="page size"):
        read_income(lambda query: [raw("FUNDING_FEE", i, "1", 11) for i in range(4)], 10, 14)
    answers = iter(["1", "2"])

    def changing(query):
        value = next(answers)
        return [raw("FUNDING_FEE", i, value, 10 + i) for i in range(3)]

    with pytest.raises(VenueLedgerError, match="changed|escaped"):
        read_income(changing, 10, 14)
    monkeypatch.setattr(window_module, "MAX_INCOME_PAGES", 2)
    many = Venue([raw("FUNDING_FEE", i, "1", 10 + i) for i in range(12)])
    with pytest.raises(VenueLedgerError, match="bounded"):
        read_income(many, 10, 30)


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
    source = BinanceVenueLedgerSource(
        spec={"trading_mode": "live", "connector": "binance_perpetual", "pairs": ["BTC-USDT"]},
        credential={"api_key": "k", "api_secret": "s"},
    )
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
    check = check_balance(reading("100", 100), reading("84.5", 200), income, currency="USDT")
    assert check.agrees
    assert check.difference == 0
    # What a caller waiting for one transfer looks at.
    assert [row.tran_id for row in check.rows if row.kind == "TRANSFER"] == [4]
    assert {row.tran_id for row in check.rows} == {2, 3, 4}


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
    for bad in [("NaN", 1, 2), ("1", 2, 1), ("1", -1, 2), ("1E+30", 1, 2)]:
        with pytest.raises(VenueLedgerError):
            WalletReading(Decimal(bad[0]), bad[1], bad[2])


# ---- the verdict ---------------------------------------------------------------------

DAY = 86_400_000
START, END = 200 * DAY, 201 * DAY


def judge(income=(), **changes):
    """A day with one funding fee, matched by the balance; ``changes`` break one thing."""
    income = income or rows(("FUNDING_FEE", 1, "5", START + 100))
    values = {
        "window_ms": (START, END),
        "read_ms": (START - 1000, END + 2000),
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
                "read_ms": (START - 499, END + 2000),
            },
        ),
        # Read up to before the balance was answered.
        (Shortfall.INCOME_NOT_COVERED, {"read_ms": (START - 1000, END + 11)}),
        # The balance was asked for before the window closed.
        (Shortfall.INCOME_NOT_COVERED, {"later": {"USDT": reading("105", END - 1)}}),
        (
            Shortfall.HISTORY_EXPIRED,
            {
                "trail": BalanceTrail(1, {"USDT": reading("100", END - 89 * DAY)}),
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
    assert judge(read_ms=(START, END + 12)).complete
    assert judge(later={"USDT": reading("105", END)}).complete
    assert judge(trail=BalanceTrail(START, {"USDT": reading("100", START + 10)})).complete
    oldest = {"USDT": reading("100", END + 12 - 89 * DAY)}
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
        read_ms=(START, END + DAY + 2000),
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
        read_ms=(END - 1, END + DAY + 2000),
        trail=first.trail,
        later={"USDT": reading("106", END + DAY + 10)},
    )
    assert second.shortfalls == (Shortfall.NO_EARLIER_BALANCE,)
    third = judge(
        rows(("FUNDING_FEE", 3, "1", END + DAY)),
        window_ms=(END + DAY, END + 2 * DAY),
        read_ms=(END, END + 2 * DAY + 2000),
        trail=second.trail,
        later={"USDT": reading("106", END + 2 * DAY + 10)},
    )
    assert third.complete


def test_the_trail_moves_past_a_day_that_only_a_person_can_explain() -> None:
    income = rows(FUNDING, ("REFERRAL_KICKBACK", 2, "1", START + 200))
    verdict = judge(income, later={"USDT": reading("106", END + 10)})
    assert verdict.trail.readings == {"USDT": reading("106", END + 10)}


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
