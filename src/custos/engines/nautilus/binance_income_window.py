"""What the USD-M wallet's income rows account for, and whether they account for all of it.

Pure judgement over rows that were already read. Nothing here asks the venue, signs a
fact or claims completeness to a consumer: the caller reads, and decides what to do.

A period's cash flows may be called complete only when two independent things agree. The
rows must all be of a kind whose meaning is known, and their sum must equal what the
wallet balance did between two readings. The rows alone cannot show that one is missing;
the balance alone cannot show what moved it.

Row fields and the three-month history follow Binance's public documentation of
``GET /fapi/v1/income``, read on 2026-12-24. No real answer has been checked against it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal, localcontext
from enum import Enum
from typing import Any, Final

from custos.core.ledger_progress import BalanceTrail, WalletReading
from custos.engines.nautilus.ledger_http import VenueLedgerError

TRANSFER: Final = "TRANSFER"
# What trading itself moves. The ledger already reports each of these: commission from
# the trade rows, the other three from the income rows.
ECONOMIC_KINDS: Final = frozenset({"REALIZED_PNL", "FUNDING_FEE", "COMMISSION", "INSURANCE_CLEAR"})
# Kinds that are understood but that no cash-flow kind can carry. A zero row moved
# nothing; any other makes the period incomplete.
UNCARRIED_KINDS: Final = frozenset(
    {"WELCOME_BONUS", "REFERRAL_KICKBACK", "COMMISSION_REBATE", "API_REBATE"}
)
# The venue keeps three months; the shortest three months are 89 days.
SUPPORTED_INCOME_AGE: Final = timedelta(days=89)
INCOME_PAGE_SIZE: Final = 1000
MAX_INCOME_PAGES: Final = 1000
# Twenty digits before the point and eighteen after hold any amount the venue reports, and
# let the most rows a read can return be summed without rounding.
_MONEY: Final = re.compile(r"-?[0-9]{1,20}(?:\.[0-9]{1,18})?")
_MONEY_DIGITS: Final = 60
# How long after its own time a row may still be posted. Binance says that funding is paid up
# to 15 seconds after the hour, and not which of the two times its row carries.
LATE_POST_MS: Final = 600_000


class Shortfall(Enum):
    """Why a period cannot be called complete. ``settles_itself``: a later read may do."""

    INCOME_NOT_COVERED = ("income_not_covered", True)
    HISTORY_EXPIRED = ("income_history_expired", False)
    UNKNOWN_KIND = ("income_kind_unknown", False)
    UNCARRIED_KIND = ("income_kind_not_carried", False)
    OTHER_SYMBOL = ("income_symbol_not_deployed", False)
    OTHER_CURRENCY = ("income_currency_not_settled", False)
    # The other history may only be late; the two are written by different systems.
    TRANSFER_UNMATCHED = ("transfer_unmatched", True)
    TRANSFER_UNEXPLAINED = ("transfer_unexplained", False)
    TRANSFER_PENDING = ("transfer_pending", True)
    # Posted after the period it belongs to was reported, so no period reports it.
    POSTED_LATE = ("income_posted_late", False)
    NO_EARLIER_BALANCE = ("no_earlier_balance", False)
    BALANCE_DIFFERS = ("balance_differs_from_income", True)

    def __init__(self, code: str, settles_itself: bool) -> None:
        self.code = code
        self.settles_itself = settles_itself


@dataclass(frozen=True, slots=True)
class IncomeRow:
    kind: str
    tran_id: int
    symbol: str
    currency: str
    amount: Decimal
    occurred_ms: int

    @property
    def key(self) -> tuple[str, int]:
        """What the venue documents as unique for one user."""

        return self.kind, self.tran_id


def _integer(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int | str):
        raise VenueLedgerError(f"Binance income has an invalid {field}")
    text = str(value)
    if not 0 < len(text) <= 20 or not text.isascii() or not text.isdecimal():
        raise VenueLedgerError(f"Binance income has an invalid {field}")
    return int(text)


def _amount(value: object) -> Decimal:
    if not isinstance(value, str) or _MONEY.fullmatch(value) is None:
        raise VenueLedgerError("Binance income amount is not plain decimal text")
    return Decimal(value)


def _name(value: object, field: str) -> str:
    if (
        not isinstance(value, str)
        or not 0 < len(value) <= 64
        or not value.isascii()
        or not value.replace("_", "").isalnum()
        or value != value.upper()
    ):
        raise VenueLedgerError(f"Binance income has an invalid {field}")
    return value


def _label(value: object, field: str) -> str:
    """A symbol or an asset. The venue lists some whose names are not ASCII."""

    if not isinstance(value, str) or not 0 < len(value) <= 64 or not value.isprintable():
        raise VenueLedgerError(f"Binance income has an invalid {field}")
    return value


def income_row(row: Mapping[str, Any]) -> IncomeRow:
    symbol = row.get("symbol")
    return IncomeRow(
        kind=_name(row.get("incomeType"), "type"),
        tran_id=_integer(row.get("tranId"), "id"),
        symbol="" if symbol is None or symbol == "" else _label(symbol, "symbol"),
        currency=_label(row.get("asset"), "asset"),
        amount=_amount(row.get("income")),
        occurred_ms=_integer(row.get("time"), "time"),
    )


def income_rows(rows: Iterable[Mapping[str, Any]]) -> tuple[IncomeRow, ...]:
    """The rows in time order, each once. One id with two contents is refused."""

    unique: dict[tuple[str, int], IncomeRow] = {}
    for raw in rows:
        row = income_row(raw)
        if unique.setdefault(row.key, row) != row:
            raise VenueLedgerError("Binance income changed within one collection")
    return tuple(sorted(unique.values(), key=lambda row: (row.occurred_ms, row.key)))


def read_income(
    get: Callable[[Mapping[str, int]], Sequence[Mapping[str, Any]]], from_ms: int, to_ms: int
) -> tuple[Mapping[str, Any], ...]:
    """Every row in ``[from_ms, to_ms]`` as the venue wrote it, both ends included.

    The documentation names no page parameter, no order, and not which rows a span that
    holds too many is answered with. So the span is walked forward by time and a full page
    has to prove itself: it must be in time order, and asking again for everything up to
    its first row must bring nothing the page did not hold. Otherwise the answer was not
    the earliest rows, some are missing, and the read is refused.

    The next page starts at the last time seen, not after it, so rows sharing that
    millisecond are read again and none is skipped. More rows in one millisecond than a
    page holds cannot be told apart from the end and are refused too.
    """

    if not 0 <= from_ms <= to_ms:
        raise VenueLedgerError("Binance income requires an ordered interval")
    found: dict[tuple[str, int], tuple[int, Mapping[str, Any]]] = {}

    def page_of(start: int, end: int) -> list[tuple[tuple[str, int], int]]:
        rows = get({"startTime": start, "endTime": end, "limit": INCOME_PAGE_SIZE})
        if len(rows) > INCOME_PAGE_SIZE:
            raise VenueLedgerError("Binance income exceeded its page size")
        page = []
        for raw in rows:
            row = income_row(raw)
            if not start <= row.occurred_ms <= end:
                raise VenueLedgerError("Binance income escaped the time window")
            if found.setdefault(row.key, (row.occurred_ms, raw)) != (row.occurred_ms, raw):
                raise VenueLedgerError("Binance income changed within one collection")
            page.append((row.key, row.occurred_ms))
        return page

    cursor = from_ms
    for _ in range(MAX_INCOME_PAGES):
        page = page_of(cursor, to_ms)
        if len(page) < INCOME_PAGE_SIZE:
            return tuple(raw for _at, raw in sorted(found.values(), key=lambda item: item[0]))
        times = [at for _key, at in page]
        if times != sorted(times):
            raise VenueLedgerError("Binance income page is not in time order")
        if times[-1] == cursor:
            raise VenueLedgerError("Binance income holds more rows in one instant than a page")
        known = len(found)
        page_of(cursor, times[0])
        if len(found) != known:
            raise VenueLedgerError("Binance income page did not start at its earliest row")
        cursor = times[-1]
    raise VenueLedgerError("Binance income exceeded bounded pagination")


@dataclass(frozen=True, slots=True)
class IncomePartition:
    """Every row in exactly one place."""

    economic: tuple[IncomeRow, ...]
    transfers: tuple[IncomeRow, ...]
    without_effect: tuple[IncomeRow, ...]
    unexplained: tuple[tuple[Shortfall, IncomeRow], ...]


def partition_income(
    rows: Iterable[IncomeRow], *, symbols: frozenset[str], currencies: frozenset[str]
) -> IncomePartition:
    """Sort rows by what they mean for a wallet that trades ``symbols``.

    ``currencies`` are the settlement currencies, the only balances that are reported.
    """

    economic, transfers, without_effect = [], [], []
    unexplained: list[tuple[Shortfall, IncomeRow]] = []
    for row in rows:
        if row.kind not in ECONOMIC_KINDS | UNCARRIED_KINDS | {TRANSFER}:
            unexplained.append((Shortfall.UNKNOWN_KIND, row))
        elif not row.amount:
            without_effect.append(row)
        elif row.kind in UNCARRIED_KINDS:
            unexplained.append((Shortfall.UNCARRIED_KIND, row))
        elif row.currency not in currencies:
            unexplained.append((Shortfall.OTHER_CURRENCY, row))
        elif row.kind == TRANSFER:
            transfers.append(row)
        # An insurance clearance may name no symbol, and the ledger reports it as is.
        elif row.symbol not in symbols and (row.symbol or row.kind != "INSURANCE_CLEAR"):
            unexplained.append((Shortfall.OTHER_SYMBOL, row))
        else:
            economic.append(row)
    return IncomePartition(
        tuple(economic), tuple(transfers), tuple(without_effect), tuple(unexplained)
    )


@dataclass(frozen=True, slots=True)
class BalanceCheck:
    currency: str
    agrees: bool
    # What the balance did beyond what the rows explain, counting every row that
    # certainly fell between the readings. Zero whenever ``agrees``.
    difference: Decimal
    # The rows counted between the readings, and those of them posted late.
    rows: tuple[IncomeRow, ...]
    late: tuple[IncomeRow, ...]
    # The later reading, with the rows that are in it. It means something when ``agrees``.
    reading: WalletReading


def check_balance(
    earlier: WalletReading,
    later: WalletReading,
    rows: Iterable[IncomeRow],
    *,
    currency: str,
    first: bool = False,
) -> BalanceCheck:
    """Does the income between two readings explain the change of the balance?

    A row stamped while a reading was under way may or may not be in that reading. The
    balance passed through the rows in time order, so only the splits that keep that
    order are tried: some first part of the rows during the earlier reading was already
    in it, and some first part of those during the later reading is in that one. Rows of
    one millisecond are not split.

    The venue may also post a row some seconds after the time it stamps on it, funding
    above all. Such a row is stamped before the earlier reading and is not among the rows
    that reading ``counted``: it moved the balance after it. For the ``first`` reading of a
    trail nothing was compared, so there the late rows may already have been in it.

    ``rows`` must hold everything from ``LATE_POST_MS`` before the earlier reading to the end
    of the later one. Whether it does is the caller's to know (see ``judge_cash_flows``).
    """

    if later.asked_ms <= earlier.answered_ms:
        raise VenueLedgerError("wallet readings overlap or are out of order")
    mine = _of_currency(rows, currency, earlier.asked_ms - LATE_POST_MS, later.answered_ms)
    new = [row for row in mine if row.key not in earlier.counted]
    late = tuple(row for row in new if row.occurred_ms < earlier.asked_ms)

    def between(start: int, end: int, late: tuple[IncomeRow, ...]) -> BalanceCheck:
        counted = (*late, *(row for row in new if start < row.occurred_ms <= end))
        with localcontext() as context:
            context.prec = _MONEY_DIGITS
            change = later.balance - earlier.balance
            difference = change - sum((row.amount for row in counted), Decimal(0))
        return BalanceCheck(
            currency, not difference, difference, counted, late, _counting(later, mine, end)
        )

    certain = between(earlier.answered_ms, later.asked_ms - 1, late)
    if certain.agrees:
        return certain
    for missed in (late, ()) if first and late else (late,):
        for start in _cuts(new, earlier):
            for end in _cuts(new, later):
                check = between(start, end, missed)
                if check.agrees:
                    return check
    return certain


def already_counting(
    reading: WalletReading, currency: str, shown: Iterable[IncomeRow]
) -> WalletReading:
    """A reading to begin a trail with. ``shown`` is the income read before the balance."""

    oldest = reading.asked_ms - LATE_POST_MS
    rows = _of_currency(shown, currency, oldest, reading.asked_ms)
    return _counting(reading, rows, reading.asked_ms - 1)


def _of_currency(
    rows: Iterable[IncomeRow], currency: str, first_ms: int, last_ms: int
) -> list[IncomeRow]:
    return sorted(
        (
            row
            for row in rows
            if row.currency == currency and first_ms <= row.occurred_ms <= last_ms
        ),
        key=lambda row: (row.occurred_ms, row.key),
    )


def _counting(reading: WalletReading, rows: Iterable[IncomeRow], end: int) -> WalletReading:
    oldest = reading.asked_ms - LATE_POST_MS
    return replace(
        reading, counted=frozenset(row.key for row in rows if oldest <= row.occurred_ms <= end)
    )


def _cuts(rows: Sequence[IncomeRow], reading: WalletReading) -> list[int]:
    """The last instant whose rows a reading may already have held, every possible one."""

    during = {
        r.occurred_ms for r in rows if reading.asked_ms <= r.occurred_ms <= reading.answered_ms
    }
    return [reading.asked_ms - 1, *sorted(during)]


@dataclass(frozen=True, slots=True)
class CashFlowVerdict:
    shortfalls: tuple[Shortfall, ...]
    # The window's rows, sorted by meaning; the reasons above are about these.
    partition: IncomePartition
    # What the next judgement starts from. It moves on whenever the balance was matched,
    # also in a period that is incomplete for another reason; while the balance differs
    # it stays, so the next judgement covers this span again.
    trail: BalanceTrail
    # Rows posted after the period they belong to was reported.
    missed: tuple[IncomeRow, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.shortfalls

    @property
    def reading_again_may_help(self) -> bool:
        """False once anything in the way needs somebody to explain it.

        A balance that differs may only be waiting for a row the venue posts late, so it
        counts as one that may help. How often to try is the caller's to bound.
        """

        return bool(self.shortfalls) and all(reason.settles_itself for reason in self.shortfalls)


def rows_within(rows: Iterable[IncomeRow], window_ms: tuple[int, int]) -> tuple[IncomeRow, ...]:
    """The rows of the half-open window ``[start, end)``."""

    start, end = window_ms
    if not 0 <= start < end:
        raise VenueLedgerError("cash-flow window requires an ordered interval")
    return tuple(row for row in rows if start <= row.occurred_ms < end)


def judge_cash_flows(
    *,
    window_ms: tuple[int, int],
    read_ms: tuple[int, int],
    income: Sequence[IncomeRow],
    symbols: frozenset[str],
    currencies: frozenset[str],
    mapped_transfers: frozenset[tuple[str, int]],
    transfer_shortfalls: Iterable[Shortfall],
    trail: BalanceTrail | None,
    later: Mapping[str, WalletReading],
) -> CashFlowVerdict:
    """Whether a snapshot of ``[window start, window end)`` may say it has every cash flow.

    ``read_ms`` is the span, both ends included, that ``income`` was read over. It must
    reach from before the trail's last reading to past the later one, because only then
    does a missing row show as a difference. ``mapped_transfers`` are the transfers whose
    other side is known, ``transfer_shortfalls`` what else the transfer records showed.
    Without a ``trail`` a new one begins with ``later`` as it is (see ``already_counting``).
    """

    window = rows_within(income, window_ms)
    if not currencies or set(later) != currencies:
        raise VenueLedgerError("cash-flow judgement needs a balance of every settled currency")
    partition = partition_income(window, symbols=symbols, currencies=currencies)
    found = {shortfall for shortfall, _row in partition.unexplained} | set(transfer_shortfalls)
    if any(row.key not in mapped_transfers for row in partition.transfers):
        found.add(Shortfall.TRANSFER_UNMATCHED)

    start, end = window_ms
    latest = max(reading.answered_ms for reading in later.values())
    covered = (
        min(reading.asked_ms for reading in later.values()) >= end
        and read_ms[0] <= start
        and read_ms[1] >= latest
    )
    oldest = start
    matched = False
    missed: tuple[IncomeRow, ...] = ()
    if trail is None or set(trail.readings) != currencies:
        found.add(Shortfall.NO_EARLIER_BALANCE)
        trail = BalanceTrail.starting_at(later)
    else:
        if trail.since_ms > start:
            found.add(Shortfall.NO_EARLIER_BALANCE)
        oldest = min(start, trail.read_from_ms(LATE_POST_MS))
        covered = covered and read_ms[0] <= oldest
        checks = check_trail(trail, later, income)
        matched = all(check.agrees for check in checks.values())
        if matched:
            later = {currency: check.reading for currency, check in checks.items()}
            missed = tuple(
                row for check in checks.values() for row in check.late if row.occurred_ms < start
            )
        else:
            found.add(Shortfall.BALANCE_DIFFERS)
        if any(row.kind == TRANSFER for row in missed):
            found.add(Shortfall.POSTED_LATE)
    if not covered:
        found.add(Shortfall.INCOME_NOT_COVERED)
    if latest - oldest > SUPPORTED_INCOME_AGE // timedelta(milliseconds=1):
        found.add(Shortfall.HISTORY_EXPIRED)
    if matched and covered and Shortfall.HISTORY_EXPIRED not in found:
        trail = BalanceTrail(trail.since_ms, dict(later))
    return CashFlowVerdict(
        tuple(reason for reason in Shortfall if reason in found), partition, trail, missed
    )


def check_trail(
    trail: BalanceTrail, later: Mapping[str, WalletReading], income: Sequence[IncomeRow]
) -> dict[str, BalanceCheck]:
    """``check_balance`` for every currency, from where ``trail`` stands to ``later``."""

    return {
        currency: check_balance(
            earlier,
            later[currency],
            income,
            currency=currency,
            first=trail.since_ms >= earlier.asked_ms,
        )
        for currency, earlier in trail.readings.items()
    }
