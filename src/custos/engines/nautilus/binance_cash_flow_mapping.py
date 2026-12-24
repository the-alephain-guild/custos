"""Which transfer each movement of the USD-M wallet was, by the venue's own number.

An income row of kind ``TRANSFER`` says how much moved and not where. The other side is
in two histories of the same sub-account: the transfers between its own wallets, and the
transfers between it and the master account. A row is matched by its number alone. An
amount and a time that look alike are never a match, only a contradiction when they
differ, and whatever is left over on either side keeps the period incomplete.

Fields follow Binance's public documentation of ``GET /sapi/v1/asset/transfer`` and
``GET /sapi/v1/sub-account/transfer/subUserHistory``, read on 2026-12-24. The
documentation does not say that these numbers are the ones the income rows carry, nor
which permission the key needs. If they are not the same, nothing here matches and every
transfer is left unexplained; it is to be measured with a real transfer before use.

Pure: no request, no signature, no claim of completeness.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Final, Literal

from custos.core.runner_fact import RunnerFactContractError, _cash_flow
from custos.core.wallet_watch import UnexplainedRow
from custos.engines.nautilus.binance_income_window import (
    TRANSFER,
    IncomeRow,
    Shortfall,
    _amount,
    _integer,
    _name,
)
from custos.engines.nautilus.ledger_http import VenueLedgerError

FUTURES_WALLET: Final = "usdm_futures"
SPOT_WALLET: Final = "spot"
# The history of own-wallet transfers answers one type at a time, so these are the ones
# to ask for. Spot is the only other wallet a first live account uses; the rest are read
# so that a movement to one of them is seen, and it then stays unexplained.
OWN_WALLET_TYPES: Final = (
    "MAIN_UMFUTURE",
    "UMFUTURE_MAIN",
    "FUNDING_UMFUTURE",
    "UMFUTURE_FUNDING",
    "MARGIN_UMFUTURE",
    "UMFUTURE_MARGIN",
    "OPTION_UMFUTURE",
    "UMFUTURE_OPTION",
)
# Asked without a type, the sub-account history answers outgoing transfers only.
SUB_ACCOUNT_DIRECTIONS: Final = MappingProxyType({1: "in", 2: "out"})
_VENUE_WALLETS: Final = MappingProxyType({"SPOT": SPOT_WALLET, "USDT_FUTURE": FUTURES_WALLET})
_OWN_STATES: Final = MappingProxyType({"CONFIRMED": "done", "PENDING": "pending", "FAILED": None})
_SUB_STATES: Final = MappingProxyType({"SUCCESS": "done", "PROCESS": "pending", "FAILURE": None})


@dataclass(frozen=True, slots=True)
class TransferRecord:
    """One transfer into or out of this sub-account's USD-M wallet, seen from it."""

    tran_id: int
    currency: str
    amount: Decimal
    incoming: bool
    # The other side; None where it is a wallet or an account this module does not carry.
    other_wallet: str | None
    counterparty: Literal["self", "master", "another"]
    state: Literal["done", "pending"]
    occurred_ms: int


def own_wallet_record(row: Mapping[str, Any]) -> TransferRecord | None:
    """A row of ``/sapi/v1/asset/transfer``; None when it moved nothing."""

    kind = row.get("type")
    if kind not in OWN_WALLET_TYPES:
        raise VenueLedgerError("Binance wallet transfer does not touch the USD-M wallet")
    state = _state(row.get("status"), _OWN_STATES)
    source, _, target = str(kind).partition("_")
    incoming = target == "UMFUTURE"
    record = TransferRecord(
        tran_id=_integer(row.get("tranId"), "transfer id"),
        currency=_name(row.get("asset"), "transfer asset"),
        amount=_positive(row.get("amount")),
        incoming=incoming,
        other_wallet=SPOT_WALLET if (source if incoming else target) == "MAIN" else None,
        counterparty="self",
        state=state or "done",
        occurred_ms=_integer(row.get("timestamp"), "transfer time"),
    )
    return record if state else None


def sub_account_record(row: Mapping[str, Any]) -> TransferRecord | None:
    """A row of ``subUserHistory``; None when it moved nothing or missed the USD-M wallet.

    The counterparty's e-mail address is not read: it is neither needed nor reported.
    """

    direction = SUB_ACCOUNT_DIRECTIONS.get(_integer(row.get("type"), "transfer direction"))
    if direction is None:
        raise VenueLedgerError("Binance sub-account transfer has an unknown direction")
    state = _state(row.get("status"), _SUB_STATES)
    source = _name(row.get("fromAccountType"), "transfer source")
    target = _name(row.get("toAccountType"), "transfer target")
    incoming = direction == "in"
    ours, other = (target, source) if incoming else (source, target)
    counterparty = row.get("counterParty")
    if not isinstance(counterparty, str) or not counterparty:
        raise VenueLedgerError("Binance sub-account transfer names no counterparty")
    record = TransferRecord(
        tran_id=_integer(row.get("tranId"), "transfer id"),
        currency=_name(row.get("asset"), "transfer asset"),
        amount=_positive(row.get("qty")),
        incoming=incoming,
        other_wallet=_VENUE_WALLETS.get(other),
        counterparty="master" if counterparty == "master" else "another",
        state=state or "done",
        occurred_ms=_integer(row.get("time"), "transfer time"),
    )
    return record if state and ours == "USDT_FUTURE" else None


def _state(
    value: object, known: Mapping[str, Literal["done", "pending"] | None]
) -> Literal["done", "pending"] | None:
    if not isinstance(value, str) or value not in known:
        raise VenueLedgerError("Binance transfer has an unknown status")
    return known[value]


def _positive(value: object) -> Decimal:
    amount = _amount(value)
    if amount <= 0:
        raise VenueLedgerError("Binance transfer amount must be positive")
    return amount


@dataclass(frozen=True, slots=True)
class TransferMapping:
    cash_flows: tuple[Mapping[str, Any], ...]
    # The income rows the flows above came from, for ``judge_cash_flows``.
    mapped: frozenset[tuple[str, int]]
    shortfalls: frozenset[Shortfall]
    # Each row or record left over, with the reason, for the log and the person.
    left_over: tuple[tuple[str, int], ...]
    # The same, as they are reported.
    unexplained: tuple[UnexplainedRow, ...] = ()


def map_transfers(
    income: Iterable[IncomeRow],
    records: Iterable[TransferRecord],
    *,
    window_ms: tuple[int, int],
    trading_mode: str,
    account_uid: int,
    sub_account: str,
) -> TransferMapping:
    """The cash flows of the window ``[start, end)`` that can be shown, and what cannot.

    A transfer belongs to the window its income row is stamped in. ``income`` and
    ``records`` must be read over a somewhat wider span than the window, because the two
    histories may stamp one transfer a moment apart. ``sub_account`` is this account's
    name on the wire; the master account is the wire's null.
    """

    start, end = window_ms
    if not 0 <= start < end:
        raise VenueLedgerError("cash-flow window requires an ordered interval")
    if trading_mode not in {"testnet", "live"} or account_uid <= 0 or not sub_account:
        raise VenueLedgerError("Binance transfer mapping has no account to speak for")
    by_number: dict[int, set[TransferRecord]] = defaultdict(set)
    for record in records:
        by_number[record.tran_id].add(record)
    rows = {row.tran_id: row for row in income if row.kind == TRANSFER and row.amount}

    flows: list[Mapping[str, Any]] = []
    mapped: set[tuple[str, int]] = set()
    shortfalls: set[Shortfall] = set()
    left_over: list[tuple[str, int]] = []
    unexplained: list[UnexplainedRow] = []

    def leave(reason: str, number: int, shortfall: Shortfall) -> None:
        shortfalls.add(shortfall)
        left_over.append((reason, number))
        moved = rows[number] if number in rows else next(iter(by_number[number]))
        unexplained.append(UnexplainedRow(shortfall.code, TRANSFER, number, moved.currency))

    for number, row in sorted(rows.items(), key=lambda item: (item[1].occurred_ms, item[0])):
        if not start <= row.occurred_ms < end:
            continue
        found = by_number.get(number)
        if not found:
            leave("no_transfer_record", number, Shortfall.TRANSFER_UNMATCHED)
            continue
        reason = _mismatch(row, found)
        if reason is not None:
            leave(reason, number, Shortfall.TRANSFER_UNEXPLAINED)
            continue
        (record,) = found
        if record.state == "pending":
            leave("still_pending", number, Shortfall.TRANSFER_PENDING)
            continue
        try:
            flow = _flow(row, record, f"binance:{trading_mode}:{account_uid}", sub_account)
        except RunnerFactContractError:
            leave("wire_cannot_carry_it", number, Shortfall.TRANSFER_UNEXPLAINED)
            continue
        flows.append(flow)
        mapped.add(row.key)
    for number, found in sorted(by_number.items()):
        if number in rows or not any(start <= record.occurred_ms < end for record in found):
            continue
        if all(record.state == "pending" for record in found):
            leave("still_pending", number, Shortfall.TRANSFER_PENDING)
        else:
            leave("no_income_row", number, Shortfall.TRANSFER_UNMATCHED)
    return TransferMapping(
        tuple(flows),
        frozenset(mapped),
        frozenset(shortfalls),
        tuple(left_over),
        tuple(unexplained),
    )


def _mismatch(row: IncomeRow, found: set[TransferRecord]) -> str | None:
    if len(found) > 1:
        return "several_transfer_records"
    (record,) = found
    if (record.currency, record.amount, record.incoming) != (
        row.currency,
        abs(row.amount),
        row.amount > 0,
    ):
        return "record_contradicts_income"
    if record.other_wallet is None:
        return "other_wallet_not_carried"
    if record.counterparty == "another":
        return "counterparty_not_the_master"
    return None


def _venue_time(milliseconds: int) -> datetime:
    try:
        return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=milliseconds)
    except OverflowError as error:
        raise VenueLedgerError("Binance transfer time is out of range") from error


def _flow(
    row: IncomeRow, record: TransferRecord, account: str, sub_account: str
) -> Mapping[str, Any]:
    ours = {"wallet_type": FUTURES_WALLET, "sub_account": sub_account}
    other = {
        "wallet_type": record.other_wallet,
        "sub_account": None if record.counterparty == "master" else sub_account,
    }
    flow = _cash_flow(
        {
            "cash_flow_id": f"{account}:{FUTURES_WALLET}:{TRANSFER}:{row.tran_id}",
            "kind": "sub_account_transfer"
            if record.counterparty == "master"
            else "internal_transfer",
            "from": other if record.incoming else ours,
            "to": ours if record.incoming else other,
            "counterparty_uid": None,
            "currency": row.currency,
            "amount": abs(row.amount),
            "fee": "0",
            "fee_currency": row.currency,
            "occurred_at": _venue_time(row.occurred_ms),
            "external_reference": None,
            "destination": None,
        }
    )
    return MappingProxyType(
        {**flow, "from": MappingProxyType(flow["from"]), "to": MappingProxyType(flow["to"])}
    )
