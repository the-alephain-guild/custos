"""Decide whether a restarted deployment may take its Binance position over again.

Pure comparison, made before the node starts: what the venue reports against what this
deployment last recorded. Nothing here reads the venue or the state store, and nothing
is signed. Quantities are compared exactly; a difference of any size is a difference.

A finding is final and the node is not started. ``unsettled`` is not a finding: the
account moved while it was being read, so the caller reads it again.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from decimal import Decimal, Inexact, localcontext
from typing import Literal

# Wide enough that no sum of venue quantities is ever rounded; rounding raises instead.
_PRECISION = 200

Side = Literal["buy", "sell"]


class TakeoverInputError(ValueError):
    """An input this comparison cannot judge; never treated as agreement."""


def _exact(value: object, field: str, *, positive: bool = False) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise TakeoverInputError(f"{field} must be a finite Decimal")
    if positive and value <= 0:
        raise TakeoverInputError(f"{field} must be greater than zero")
    return value


def _side(value: object) -> None:
    if value not in ("buy", "sell"):
        raise TakeoverInputError("side must be buy or sell")


def _total(values: Iterable[Decimal]) -> Decimal:
    with localcontext() as context:
        context.prec = _PRECISION
        context.traps[Inexact] = True
        try:
            return sum(values, Decimal(0))
        except Inexact as exc:
            raise TakeoverInputError("quantities cannot be summed exactly") from exc


@dataclass(frozen=True, slots=True)
class VenuePosition:
    symbol: str
    position_side: str
    quantity: Decimal

    def __post_init__(self) -> None:
        _exact(self.quantity, "position quantity")


@dataclass(frozen=True, slots=True)
class VenueStop:
    """Stop terms read with the working orders, independently of the engine cache."""

    order_id: int
    side: Side
    order_type: str
    reduce_only: bool
    remaining: Decimal | None  # None only for an explicit close-position order.
    trigger: Decimal | None


@dataclass(frozen=True, slots=True)
class VenueOpenOrder:
    """An order the venue is still working, by the id the venue knows it under."""

    venue_id: str | None
    symbol: str
    conditional: bool
    stop: VenueStop | None = None


@dataclass(frozen=True, slots=True)
class SymbolSettings:
    symbol: str
    margin_type: str
    leverage: int


@dataclass(frozen=True, slots=True)
class VenueAccount:
    """One reading of the account, reduced to what the market price does not move."""

    assets: tuple[tuple[str, Decimal], ...]
    positions: tuple[VenuePosition, ...]
    open_orders: tuple[VenueOpenOrder, ...]
    settings: tuple[SymbolSettings, ...]
    multi_assets_margin: bool
    dual_side_position: bool

    def __post_init__(self) -> None:
        for _asset, total in self.assets:
            _exact(total, "wallet balance")

    def net(self, symbol: str) -> Decimal:
        return _total(row.quantity for row in self.positions if row.symbol == symbol)


@dataclass(frozen=True, slots=True)
class VenueFill:
    """One execution as the venue lists it."""

    trade_id: int
    order_id: int
    side: Side
    price: Decimal
    quantity: Decimal
    fee: Decimal
    fee_asset: str
    realized_pnl: Decimal
    maker: bool
    time_ms: int


@dataclass(frozen=True, slots=True)
class VenueTrade:
    trade_id: str
    side: Side
    quantity: Decimal
    # What it takes to book the trade; the comparison itself does not look at it.
    fill: VenueFill | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        _side(self.side)
        _exact(self.quantity, "trade quantity", positive=True)

    @property
    def signed(self) -> Decimal:
        # copy_negate, unlike unary minus, never rounds to the ambient precision.
        return self.quantity if self.side == "buy" else self.quantity.copy_negate()


@dataclass(frozen=True, slots=True)
class OrderOutcome:
    """What the venue says of one order this deployment had not finished with.

    A conditional order fills nothing itself: ``filled`` and ``trades`` are those of the
    order it triggered. ``unknown`` covers an order the venue has no record of.
    """

    standing: Literal["resting", "over", "unknown"]
    filled: Decimal = Decimal(0)
    trades: tuple[VenueTrade, ...] = ()
    # Of the order that filled, for booking.
    order_type: str | None = field(default=None, compare=False)
    quantity: Decimal | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if self.standing not in ("resting", "over", "unknown"):
            raise TakeoverInputError("order standing is not supported")
        if _exact(self.filled, "filled quantity") < 0:
            raise TakeoverInputError("filled quantity must not be negative")
        if len({trade.trade_id for trade in self.trades}) != len(self.trades):
            raise TakeoverInputError("one order repeats a trade id")


@dataclass(frozen=True, slots=True)
class RecordedOrder:
    """An order this deployment placed.

    ``released``: its end was reported, and it is kept only for a fill that comes late. Of
    such an order the venue may have no record any more; of any other it must.
    """

    venue_id: str
    symbol: str
    side: Side
    released: bool = False

    def __post_init__(self) -> None:
        _side(self.side)


@dataclass(frozen=True, slots=True)
class RecordedLot:
    symbol: str
    side: Side
    quantity: Decimal

    def __post_init__(self) -> None:
        _side(self.side)
        _exact(self.quantity, "lot quantity", positive=True)

    @property
    def signed(self) -> Decimal:
        return self.quantity if self.side == "buy" else self.quantity.copy_negate()


@dataclass(frozen=True, slots=True)
class DeploymentRecord:
    symbols: tuple[str, ...]
    settlement_currency: str
    leverage: int
    lots: tuple[RecordedLot, ...]
    orders: tuple[RecordedOrder, ...]


@dataclass(frozen=True, slots=True)
class MissedTrade:
    """A fill of this deployment's own order that it has not recorded yet."""

    order: RecordedOrder
    trade: VenueTrade


@dataclass(frozen=True, slots=True)
class Finding:
    code: str
    subject: str


@dataclass(frozen=True, slots=True)
class TakeoverDecision:
    """``findings`` empty and ``unsettled`` false is the only agreement.

    Findings come most basic first, and the first gives the code: when an account is not
    set up as approved, what its positions add up to says little.
    """

    findings: tuple[Finding, ...]
    unsettled: bool
    missed: tuple[MissedTrade, ...] = ()

    @property
    def accepted(self) -> bool:
        return not self.findings and not self.unsettled

    @property
    def code(self) -> str | None:
        return self.findings[0].code if self.findings else None


def decide_takeover(
    record: DeploymentRecord,
    before: VenueAccount,
    outcomes: dict[str, OrderOutcome],
    after: VenueAccount,
    *,
    is_recorded: Callable[[RecordedOrder, VenueTrade], bool],
) -> TakeoverDecision:
    """Compare the record with the account as it stood while the orders were looked up.

    ``outcomes`` is keyed by the recorded order's venue id and read between the two
    account readings, so a stop that triggers in between shows as a difference and not
    as a wrong position. ``is_recorded`` answers by trade id, from the same key that
    keeps a fill from being booked twice.
    """
    if before != after:
        return TakeoverDecision((), True)
    found = [*_scope(record), *_configuration(record, after)]
    authorized = set(record.symbols)
    found += [
        Finding("unauthorized_instrument_position", row.symbol)
        for row in after.positions
        if row.quantity != 0 and row.symbol not in authorized
    ]
    placed = {order.venue_id: order for order in record.orders}
    if len(placed) != len(record.orders):
        raise TakeoverInputError("two recorded orders share one venue id")
    working = {}
    for row in after.open_orders:
        mine = placed.get(row.venue_id) if row.venue_id is not None else None
        if mine is None or mine.symbol != row.symbol:
            found.append(Finding("foreign_open_order", row.venue_id or row.symbol))
        else:
            working[row.venue_id] = row

    trade_ids: set[str] = set()
    missed: list[MissedTrade] = []
    for order in record.orders:
        outcome = outcomes.get(order.venue_id)
        if outcome is not None and outcome.standing == "unknown" and order.released:
            continue
        if outcome is None or outcome.standing == "unknown":
            found.append(Finding("backfill_incomplete", order.venue_id))
            continue
        if (outcome.standing == "resting") != (order.venue_id in working):
            # The venue's own two answers disagree; a later pair will not.
            return TakeoverDecision((), True)
        # A self-match can give two orders the same trade number. Both the
        # exposure ledger and the signed fill stream key by trade, so the two
        # legs cannot be recovered separately, even if the net position agrees.
        ids = {trade.trade_id for trade in outcome.trades}
        if not trade_ids.isdisjoint(ids):
            found.append(Finding("backfill_incomplete", order.venue_id))
            continue
        trade_ids.update(ids)
        new = _missed(order, outcome, is_recorded)
        if new is None:
            found.append(Finding("backfill_incomplete", order.venue_id))
        else:
            missed += new

    # A sum that leaves out a fill nobody could account for would blame the position.
    if not any(finding.code == "backfill_incomplete" for finding in found):
        for symbol in record.symbols:
            held = _total(
                [lot.signed for lot in record.lots if lot.symbol == symbol]
                + [item.trade.signed for item in missed if item.order.symbol == symbol]
            )
            if held != after.net(symbol):
                found.append(Finding("position_mismatch", symbol))
    return TakeoverDecision(tuple(found), False, () if found else tuple(missed))


def _scope(record: DeploymentRecord) -> list[Finding]:
    if len(record.symbols) != 1:
        return [Finding("unsupported_takeover_scope", ",".join(record.symbols))]
    outside = {row.symbol for row in (*record.lots, *record.orders)} - set(record.symbols)
    return [Finding("unsupported_takeover_scope", symbol) for symbol in sorted(outside)]


def _configuration(record: DeploymentRecord, account: VenueAccount) -> list[Finding]:
    wrong = []
    if account.multi_assets_margin is not False:
        wrong.append("multi_assets_margin")
    if account.dual_side_position is not False or any(
        row.position_side != "BOTH" for row in account.positions
    ):
        wrong.append("position_mode")
    wrong += [
        asset
        for asset, total in account.assets
        if total != 0 and asset != record.settlement_currency
    ]
    for symbol in record.symbols:
        rows = [row for row in account.settings if row.symbol == symbol]
        if len(rows) != 1 or rows[0].margin_type != "ISOLATED":
            wrong.append(f"margin_type:{symbol}")
        if len(rows) != 1 or rows[0].leverage != record.leverage:
            wrong.append(f"leverage:{symbol}")
    return [Finding("account_configuration_mismatch", subject) for subject in wrong]


def _missed(
    order: RecordedOrder,
    outcome: OrderOutcome,
    is_recorded: Callable[[RecordedOrder, VenueTrade], bool],
) -> list[MissedTrade] | None:
    """The fills still to be booked, or None when the venue's account of them has a gap."""

    if any(trade.side != order.side for trade in outcome.trades):
        return None
    if _total(trade.quantity for trade in outcome.trades) != outcome.filled:
        return None
    return [MissedTrade(order, trade) for trade in outcome.trades if not is_recorded(order, trade)]


def check_after_start(
    symbols: tuple[str, ...],
    *,
    engine: dict[str, Decimal],
    venue: VenueAccount,
    held: dict[str, Decimal],
) -> tuple[Finding, ...]:
    """The three net positions once the node runs: the engine's, the venue's, the record's.

    A symbol missing from ``engine`` or ``held`` counts as unread, not as flat.
    """
    found = []
    for symbol in sorted({*symbols, *engine, *held, *(row.symbol for row in venue.positions)}):
        if not engine.get(symbol) == held.get(symbol) == venue.net(symbol):
            found.append(Finding("post_start_mismatch", symbol))
    return tuple(found)


__all__ = [
    "DeploymentRecord",
    "Finding",
    "MissedTrade",
    "OrderOutcome",
    "RecordedLot",
    "RecordedOrder",
    "SymbolSettings",
    "TakeoverDecision",
    "TakeoverInputError",
    "VenueAccount",
    "VenueFill",
    "VenueOpenOrder",
    "VenueStop",
    "VenuePosition",
    "VenueTrade",
    "check_after_start",
    "decide_takeover",
]
