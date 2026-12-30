"""Reads the USD-M wallet's movements and says whether they are all accounted for.

Joins the reads of the ledger source with the two pure judgements: what each income row is
and whether the balance agrees (``binance_income_window``), and which transfer a movement
was (``binance_cash_flow_mapping``).

The order of the reads is what the judgement rests on. The time the ledger observed is
fixed first, then the balance is read, then the income up to after the balance was
answered. So every row up to the observed time is one the balance was checked against.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any, Protocol

from custos.core.ledger_progress import BalanceTrail, WalletReading, WalletTrail
from custos.core.log import get_logger
from custos.core.wallet_watch import LateRow, UnexplainedRow, WalletObservation
from custos.engines.nautilus.binance_cash_flow_mapping import (
    OWN_WALLET_TYPES,
    SUB_ACCOUNT_DIRECTIONS,
    TransferRecord,
    map_transfers,
    own_wallet_record,
    sub_account_record,
)
from custos.engines.nautilus.binance_income_window import (
    LATE_POST_MS,
    SUPPORTED_INCOME_AGE,
    TRANSFER,
    IncomeRow,
    Shortfall,
    already_counting,
    check_trail,
    income_rows,
    judge_cash_flows,
    partition_income,
    rows_within,
)
from custos.engines.nautilus.ledger_http import VenueLedgerError

_log = get_logger("custos.binance-cash-ledger")

# The two histories may stamp one transfer a moment apart.
_STAMP_MARGIN_MS = 3_600_000
_OWN_PAGE_SIZE = 100
_MAX_OWN_PAGES = 20
_SUB_PAGE_SIZE = 200
_MAX_AGE_MS = SUPPORTED_INCOME_AGE // timedelta(milliseconds=1)


class WalletReads(Protocol):
    """What a ledger source offers; each call is one signed or public read."""

    @property
    def wallet_account(self) -> str | None: ...

    @property
    def wallet_symbols(self) -> frozenset[str]: ...

    @property
    def wallet_currencies(self) -> frozenset[str]: ...

    @property
    def wallet_mode(self) -> str: ...

    def server_time_ms(self) -> int: ...

    def read_wallet_balances(self) -> Mapping[str, str]: ...

    def read_income(self, from_ms: int, to_ms: int) -> Sequence[Mapping[str, Any]]: ...

    def read_own_transfers(self, query: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def read_sub_account_transfers(
        self, query: Mapping[str, Any]
    ) -> Sequence[Mapping[str, Any]]: ...


@dataclass(frozen=True, slots=True)
class CashMovements:
    income: tuple[Mapping[str, Any], ...]
    cash_flows: tuple[Mapping[str, Any], ...]
    complete: bool
    may_settle: bool
    wallet: WalletTrail
    # The transfers in the way, and the rows no period reports.
    unexplained: tuple[UnexplainedRow, ...] = ()


def _read_balance(
    reads: WalletReads, asked_ms: int, trail: BalanceTrail | None
) -> dict[str, WalletReading]:
    """The balance now. Where it begins a trail, the income it already holds is read first."""
    shown = (
        income_rows(reads.read_income(max(0, asked_ms - LATE_POST_MS), asked_ms))
        if trail is None
        else ()
    )
    balances = reads.read_wallet_balances()
    answered_ms = reads.server_time_ms()
    if set(balances) != reads.wallet_currencies:
        raise VenueLedgerError("Binance account does not report every settled currency")
    try:
        return {
            currency: already_counting(
                WalletReading(Decimal(balance), asked_ms, answered_ms), currency, shown
            )
            for currency, balance in balances.items()
        }
    except ValueError as error:
        raise VenueLedgerError(str(error)) from error


def _usable(trail: BalanceTrail | None, reads: WalletReads, now_ms: int) -> BalanceTrail | None:
    """The trail, unless the venue no longer answers for its span or it is of other currencies."""
    if (
        trail is None
        or set(trail.readings) != reads.wallet_currencies
        or now_ms - trail.read_from_ms(LATE_POST_MS) > _MAX_AGE_MS
    ):
        return None
    return trail


def collect_cash_movements(
    reads: WalletReads, kept: BalanceTrail | None, *, from_ms: int, observed_ms: int
) -> CashMovements:
    """The cash flows of ``[from_ms, observed_ms)`` and whether they are all of them.

    ``kept`` is loaded before ``observed_ms`` was read, or its reading could be the later one.
    """
    account = reads.wallet_account
    if account is None:
        raise VenueLedgerError("Binance cash flows need the account the specification names")
    trail = _usable(kept, reads, observed_ms)
    later = _read_balance(reads, observed_ms, trail)
    answered_ms = max(reading.answered_ms for reading in later.values())
    read_from = from_ms if trail is None else min(from_ms, trail.read_from_ms(LATE_POST_MS))
    raw = tuple(reads.read_income(read_from, answered_ms))
    income = income_rows(raw)
    window = (from_ms, observed_ms)
    moved = [row for row in rows_within(income, window) if row.kind == TRANSFER and row.amount]
    mapping = map_transfers(
        income,
        _transfer_records(reads, moved),
        window_ms=window,
        trading_mode=reads.wallet_mode,
        account_uid=int(account),
        sub_account=account,
    )
    verdict = judge_cash_flows(
        window_ms=window,
        read_ms=(read_from, answered_ms),
        income=income,
        symbols=reads.wallet_symbols,
        currencies=reads.wallet_currencies,
        mapped_transfers=mapping.mapped,
        transfer_shortfalls=mapping.shortfalls,
        trail=trail,
        later=later,
    )
    if not verdict.complete:
        _log.warning(
            "binance_cash_flows_incomplete",
            reasons=[shortfall.code for shortfall in verdict.shortfalls],
            transfers=[reason for reason, _number in mapping.left_over],
        )
    return CashMovements(
        raw,
        mapping.cash_flows,
        verdict.complete,
        verdict.reading_again_may_help,
        WalletTrail(account, verdict.trail),
        (
            *mapping.unexplained,
            *(
                UnexplainedRow(Shortfall.POSTED_LATE.code, row.kind, row.tran_id, row.currency)
                for row in verdict.missed
            ),
        ),
    )


def observe_wallet(reads: WalletReads, kept: BalanceTrail | None) -> WalletObservation:
    """Follow the balance from where it was last matched to now.

    ``kept`` is loaded before the call. Without one that can be used a new trail begins here.
    """
    account = reads.wallet_account
    if account is None:
        raise VenueLedgerError("Binance wallet needs the account the specification names")
    asked_ms = reads.server_time_ms()
    trail = _usable(kept, reads, asked_ms)
    later = _read_balance(reads, asked_ms, trail)
    answered_ms = max(reading.answered_ms for reading in later.values())
    if trail is None:
        return WalletObservation(
            WalletTrail(account, BalanceTrail.starting_at(later)), {}, read_at_ms=answered_ms
        )
    income = income_rows(reads.read_income(trail.read_from_ms(LATE_POST_MS), answered_ms))
    before = trail.readings
    asked_before = min(reading.asked_ms for reading in before.values())
    checks = list(check_trail(trail, later, income).values())
    matched = all(check.agrees for check in checks)
    if matched:
        trail = BalanceTrail(trail.since_ms, {check.currency: check.reading for check in checks})
    # A row of a currency nobody follows is in no reading, so only its time says it is new.
    new = [
        row
        for row in income
        if (
            row.key not in before[row.currency].counted
            if row.currency in before
            else row.occurred_ms >= asked_before
        )
    ]
    partition = partition_income(
        new, symbols=reads.wallet_symbols, currencies=reads.wallet_currencies
    )
    counted = {row.key for check in checks for row in check.rows}
    late = {row.key for check in checks for row in check.late}
    return WalletObservation(
        WalletTrail(account, trail),
        {check.currency: check.difference for check in checks if not check.agrees},
        tuple(
            UnexplainedRow(reason.code, row.kind, row.tran_id, row.currency)
            for reason, row in partition.unexplained
        ),
        tuple(
            LateRow(
                UnexplainedRow(Shortfall.POSTED_LATE.code, row.kind, row.tran_id, row.currency),
                row.occurred_ms,
                transfer=row.kind == TRANSFER,
            )
            for row in new
            if matched and row.key in late
        ),
        matched and any(row.key in counted for row in partition.transfers),
        read_at_ms=answered_ms,
    )


def _transfer_records(reads: WalletReads, moved: Sequence[IncomeRow]) -> list[TransferRecord]:
    """The transfers around ``moved``; none is asked for when nothing was moved.

    A transfer the income does not show changes the balance, and that is how it is noticed.
    A history that cannot be read leaves the transfer unmatched and the rest of the ledger
    as it is.
    """
    if not moved:
        return []
    from_ms = moved[0].occurred_ms - _STAMP_MARGIN_MS
    to_ms = moved[-1].occurred_ms + _STAMP_MARGIN_MS
    try:
        found = [own_wallet_record(row) for row in _own_transfers(reads, from_ms, to_ms)]
        for direction in SUB_ACCOUNT_DIRECTIONS:
            rows = reads.read_sub_account_transfers(
                {
                    "type": direction,
                    "startTime": from_ms,
                    "endTime": to_ms,
                    "limit": _SUB_PAGE_SIZE,
                }
            )
            # This history has no pages: a full answer may have left some out.
            if len(rows) >= _SUB_PAGE_SIZE:
                raise VenueLedgerError("Binance sub-account transfers do not fit one answer")
            found.extend(sub_account_record(row) for row in rows)
    except VenueLedgerError as error:
        _log.error("binance_transfer_history_unreadable", error=str(error))
        return []
    return [record for record in found if record is not None]


def _own_transfers(reads: WalletReads, from_ms: int, to_ms: int) -> Iterable[Mapping[str, Any]]:
    for kind in OWN_WALLET_TYPES:
        for page in range(1, _MAX_OWN_PAGES + 1):
            answer = reads.read_own_transfers(
                {
                    "type": kind,
                    "startTime": from_ms,
                    "endTime": to_ms,
                    "current": page,
                    "size": _OWN_PAGE_SIZE,
                }
            )
            rows = answer.get("rows", [])
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise VenueLedgerError("Binance wallet transfers are malformed")
            yield from rows
            if len(rows) < _OWN_PAGE_SIZE:
                break
        else:
            raise VenueLedgerError("Binance wallet transfers exceeded bounded pagination")
