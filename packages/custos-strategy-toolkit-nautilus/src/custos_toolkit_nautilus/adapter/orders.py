# shared/nautilus/orders.py
"""
Order submitters for NautilusTrader stop loss and take profit orders.

Provides clean interfaces for creating SL/TP orders based on trading signals
and position state, separating order creation logic from strategy implementation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import TYPE_CHECKING, cast

from custos_toolkit.position.dust import floor_to_step
from custos_toolkit.risk.orders import OrderPriceCalculator
from custos_toolkit.signals.types import Signal, SignalDirection
from nautilus_trader.model import (
    ClientOrderId,
    InstrumentId,
    OrderSide,
    OrderType,
    Price,
    Quantity,
    TimeInForce,
    TrailingOffsetType,
    TriggerType,
)

from .runtime_types import Cache, Instrument, Logger, Order, OrderFactory, Position
from .scaled_exit_ladder import ScaledExitLadder
from .spot_inventory import read_tradable_minimum
from .strategy_core import order_only_reduces, read_order_form

if TYPE_CHECKING:
    from .config.risk import ScaledTakeProfitConfig, StopLossTrailingConfig

# In-flight window (ns) that blocks re-submitting a full close after one is sent,
# a safety net against losing a fill and getting stuck. Shared by every close
# submission site (tick exit + bar exit) so a single position has one close in flight.
_CLOSE_INFLIGHT_TIMEOUT_NS: int = 5_000_000_000  # 5s


@dataclass
class OrderTracker:
    """
    Tracks pending entry and SL/TP order IDs for position management.

    Centralizes order ID tracking that was previously scattered across
    base_strategy.py state variables.
    """

    _sl_order_ids: list[ClientOrderId] = field(default_factory=list, repr=False)
    _tp_order_ids: list[ClientOrderId] = field(default_factory=list, repr=False)
    # Closes this strategy sent. A close on a cash account carries no reduce-only flag,
    # so the id is the only thing that says a rejection of it is a failed close.
    _close_order_ids: list[ClientOrderId] = field(default_factory=list, repr=False)
    _exchange_sl_order_ids: list[ClientOrderId] = field(default_factory=list, repr=False)
    _protection_quantities: dict[ClientOrderId, Decimal] = field(default_factory=dict, repr=False)
    # Protective orders whose submission raised while the cache could not be read: they
    # may have left, and are judged again once the cache can say whether it holds them.
    _submission_unknown: set[ClientOrderId] = field(default_factory=set, repr=False)
    _at_loss_bound: set[ClientOrderId] = field(default_factory=set, repr=False)
    _entry_order_id: ClientOrderId | None = field(default=None, repr=False)
    # Direction of the pending entry order: 1 = long, -1 = short, 0 = none. Lets callers
    # tell a trend-aligned pending entry from a stale opposite one.
    _entry_side: int = field(default=0, repr=False)
    # One OrderFilled event represents one trade lot, not necessarily the terminal
    # fill of the source order. Keep cumulative fill/protection quantities until the
    # entry order reaches a terminal state. For reversals, the initial quantity only
    # closes the prior position and must not be mislabeled as new exposure.
    _entry_filled_quantity: Decimal = field(default_factory=lambda: Decimal("0"), repr=False)
    _entry_exposure_offset_quantity: Decimal = field(
        default_factory=lambda: Decimal("0"), repr=False
    )
    _entry_protected_quantity: Decimal = field(default_factory=lambda: Decimal("0"), repr=False)
    # What the entry reserved, and the order size that reservation bought. A submitted
    # order is not a position: if it terminates without filling, the part that never
    # filled was never spent and has to go back.
    _entry_reserved_capital: Decimal = field(default_factory=lambda: Decimal("0"), repr=False)
    _entry_order_quantity: Decimal = field(default_factory=lambda: Decimal("0"), repr=False)
    # Full-close in-flight / cooldown gate. 0 = a close may be submitted; > 0 = blocked
    # until this timestamp (ns). Set to now+timeout after submitting a close (in-flight
    # protection) and to now+cooldown after a close is rejected (backoff retry). Prevents
    # a reduce-only close order from flooding every tick and triggering -2022.
    _closing_deadline_ns: int = field(default=0, repr=False)
    # Whether that deadline is a close's that was sent, not a back-off after a refused one.
    _close_sent: bool = field(default=False, repr=False)
    # Consecutive logical-reject count for reduce-only close orders (-2022 etc.).
    # Incremented per logical reject; reset only on confirmed position close. A position the
    # venue can never reduce accumulates rejects until the halt threshold pauses the strategy
    # for manual intervention. Not touched by clear()/clear_closing() (those clear order-id
    # tracking after a reject/reversal, not on a real close) so the count survives to accumulate.
    _close_reject_count: int = field(default=0, repr=False)
    # Set only on positive evidence that the venue refused reduce-only itself, and only
    # this may drop reduce_only from the next close. Cleared on a confirmed close.
    _reduce_only_refused: bool = field(default=False, repr=False)
    # Distinct orders refused in the current position, never the generic breaker count.
    _refused_close_ids: set[ClientOrderId] = field(default_factory=set, repr=False)
    # The plain close is one attempt per position, so this records that it was spent.
    _plain_close_submitted: bool = field(default=False, repr=False)
    # When the position now held began, on the strategy's clock; None before one is seen.
    # A netting position closed and opened again keeps its id, and only its ts_opened
    # changes; an add changes neither.
    _lifecycle_start_ns: int | None = field(default=None, repr=False)
    _lifecycle_opened_ns: int | None = field(default=None, repr=False)

    @staticmethod
    def _protection_quantity(quantity: Quantity | Decimal | None) -> Decimal:
        return Decimal("0") if quantity is None else Decimal(str(quantity))

    def set_sl_order(
        self,
        order_id: ClientOrderId,
        quantity: Quantity | Decimal | None = None,
    ) -> None:
        """Replace tracked stop-loss lots with one canonical order."""
        for prior in self._sl_order_ids:
            self._protection_quantities.pop(prior, None)
        self._sl_order_ids = [order_id]
        self._protection_quantities[order_id] = self._protection_quantity(quantity)

    def add_sl_order(
        self,
        order_id: ClientOrderId,
        quantity: Quantity | Decimal | None = None,
    ) -> None:
        """Track an additional stop-loss lot created by a partial fill."""
        if order_id not in self._sl_order_ids:
            self._sl_order_ids.append(order_id)
        if quantity is not None:
            self._protection_quantities[order_id] = self._protection_quantity(quantity)

    def add_tp_order(
        self, order_id: ClientOrderId, quantity: Quantity | Decimal | None = None
    ) -> None:
        """Add a take profit order ID, and what it is for."""
        self._tp_order_ids.append(order_id)
        if quantity is not None:
            self._protection_quantities[order_id] = self._protection_quantity(quantity)

    def set_tp_orders(self, order_ids: list[ClientOrderId]) -> None:
        """Set all take profit order IDs at once."""
        self._tp_order_ids = list(order_ids)

    def add_close_order(self, order_id: ClientOrderId) -> None:
        """Record a close this strategy is about to submit."""
        if order_id not in self._close_order_ids:
            self._close_order_ids.append(order_id)

    def set_exchange_sl_order(
        self,
        order_id: ClientOrderId,
        quantity: Quantity | Decimal | None = None,
    ) -> None:
        """Replace exchange-managed stop lots with one canonical order."""
        for prior in self._exchange_sl_order_ids:
            self._protection_quantities.pop(prior, None)
        self._exchange_sl_order_ids = [order_id]
        self._protection_quantities[order_id] = self._protection_quantity(quantity)

    def add_exchange_sl_order(
        self,
        order_id: ClientOrderId,
        quantity: Quantity | Decimal | None = None,
    ) -> None:
        """Track an additional exchange-managed stop lot from a partial fill."""
        if order_id not in self._exchange_sl_order_ids:
            self._exchange_sl_order_ids.append(order_id)
        if quantity is not None:
            self._protection_quantities[order_id] = self._protection_quantity(quantity)

    def set_entry_order(
        self,
        order_id: ClientOrderId,
        side: int = 0,
        *,
        exposure_offset_quantity: Decimal | None = None,
        reserved_capital: Decimal | None = None,
        order_quantity: Quantity | Decimal | None = None,
    ) -> None:
        """Set the pending entry order ID and its direction (1=long, -1=short)."""
        offset = (
            Decimal("0")
            if exposure_offset_quantity is None
            else Decimal(str(exposure_offset_quantity))
        )
        if offset < 0:
            raise ValueError("entry exposure offset quantity must be non-negative")
        self._entry_order_id = order_id
        self._entry_side = side
        self._entry_filled_quantity = Decimal("0")
        self._entry_exposure_offset_quantity = offset
        self._entry_protected_quantity = Decimal("0")
        self._entry_reserved_capital = (
            Decimal("0") if reserved_capital is None else Decimal(str(reserved_capital))
        )
        self._entry_order_quantity = (
            Decimal("0") if order_quantity is None else Decimal(str(order_quantity))
        )

    def record_entry_fill(self, fill_quantity: Decimal) -> tuple[Decimal, bool]:
        """Return the newly opened exposure requiring its own protective lot.

        The first part of a reversal order closes the old position. Only cumulative
        fill beyond that offset opens exposure in the target direction. The boolean
        identifies the first positive exposure lot so tick-based protection is
        initialized once without being reset on every partial fill.
        """
        quantity = Decimal(str(fill_quantity))
        if quantity <= 0:
            raise ValueError("entry fill quantity must be positive")
        previous_protected = self._entry_protected_quantity
        self._entry_filled_quantity += quantity
        target_exposure = max(
            self._entry_filled_quantity - self._entry_exposure_offset_quantity,
            Decimal("0"),
        )
        protection_delta = max(target_exposure - previous_protected, Decimal("0"))
        self._entry_protected_quantity = target_exposure
        return protection_delta, previous_protected == 0 and protection_delta > 0

    def rebase_entry_protection(self) -> None:
        """The exposure this entry opened has gone; what fills next opens a new one.

        The order is still working and still owned -- its later lots arrive under the
        same id. What ended is the position those earlier lots built, so everything
        filled so far stops counting towards the open position and the next lot is
        the first of a new one.

        ``_entry_exposure_offset_quantity`` already means "the part of this order
        that does not open exposure in the current position": a reversal uses it for
        the part that closes the old side, and this uses it for the part that opened
        a position which has since been closed.
        """
        self._entry_exposure_offset_quantity = self._entry_filled_quantity
        self._entry_protected_quantity = Decimal("0")

    def clear_entry_order(self) -> None:
        """Clear only the entry order ID (e.g., after fill or cancel)."""
        self._entry_order_id = None
        self._entry_side = 0
        self._entry_filled_quantity = Decimal("0")
        self._entry_exposure_offset_quantity = Decimal("0")
        self._entry_protected_quantity = Decimal("0")
        self._entry_reserved_capital = Decimal("0")
        self._entry_order_quantity = Decimal("0")

    @property
    def entry_unfilled_capital(self) -> Decimal:
        """The reserved capital covering the part of the entry that never filled.

        With no recorded order size the whole reservation is treated as unfilled,
        which is the safe direction: returning capital that was never spent.
        """
        if self._entry_order_quantity <= 0:
            return self._entry_reserved_capital
        unfilled = max(self._entry_order_quantity - self._entry_filled_quantity, Decimal("0"))
        return self._entry_reserved_capital * unfilled / self._entry_order_quantity

    @property
    def entry_has_fills(self) -> bool:
        """Whether any part of the tracked entry reached the book."""
        return self._entry_filled_quantity > 0

    def clear(self) -> None:
        """Clear all tracked order IDs."""
        self.clear_protection_orders()
        self.clear_entry_order()

    def clear_protection_orders(self) -> None:
        """Clear protective orders while retaining an in-flight reversal entry."""
        self._sl_order_ids = []
        self._tp_order_ids = []
        self._close_order_ids = []
        self._exchange_sl_order_ids = []
        self._protection_quantities = {}
        self._submission_unknown = set()
        self._at_loss_bound = set()
        self._closing_deadline_ns = 0

    def clear_all_but_stops(self) -> None:
        """Clear the take-profits and the closes, whose cancels or ends are under way."""
        for order_id in self._tp_order_ids:
            self._protection_quantities.pop(order_id, None)
        self._tp_order_ids = []
        self._close_order_ids = []
        self._closing_deadline_ns = 0

    # Full-close in-flight / cooldown gate.

    def can_submit_close(self, now_ns: int) -> bool:
        """Return True when a new full-close order may be submitted.

        Returns False while blocked (in-flight not yet timed out / post-reject cooldown),
        so a reduce-only close order can't flood every tick.
        """
        return now_ns >= self._closing_deadline_ns

    def close_is_on_its_way(self, now_ns: int) -> bool:
        """Whether a close was sent and neither ended nor timed out."""
        return self._close_sent and now_ns < self._closing_deadline_ns

    def mark_closing(self, now_ns: int, timeout_ns: int) -> None:
        """Mark a full-close order in-flight; block re-submission until timeout.

        The timeout is a safety net: if a close order neither fills nor is rejected (a
        lost order), a retry is allowed after it, so the position can't get stuck unclosed.
        """
        self._close_sent = True
        self._closing_deadline_ns = now_ns + timeout_ns

    def set_close_cooldown(self, now_ns: int, cooldown_ns: int) -> None:
        """Apply a post-rejection backoff before the next close attempt."""
        self._close_sent = False
        self._closing_deadline_ns = now_ns + cooldown_ns

    def clear_closing(self) -> None:
        """Clear the close gate (e.g. on confirmed position close)."""
        self._closing_deadline_ns = 0

    # Consecutive close-reject count (feeds the halt threshold).

    def record_close_reject(self) -> None:
        """Increment the consecutive close-order reject count."""
        self._close_reject_count += 1

    def reset_close_rejects(self) -> None:
        """Reset close-rejection state (on confirmed position close).

        This clears the escape hatch too: the position it was opened for is gone, so a
        later close must start from the protective form again.
        """
        self._close_reject_count = 0
        self._reduce_only_refused = False
        self._refused_close_ids.clear()
        self._plain_close_submitted = False

    # The position's lifecycle: from no position (or the other side) to one, until it is
    # confirmed closed.

    def observe_position(self, ts_opened: int | None, now_ns: int) -> None:
        """What the cache holds now: the open position's ``ts_opened``, or None for none.

        A position seen for the first time, or with another ``ts_opened`` than the last
        one seen (a flip, or a netting position closed and opened again), begins a new
        lifecycle at ``now_ns`` without inheriting refusal evidence. An add changes nothing.
        The one plain close attempt stays spent until the position is confirmed closed.
        """
        if ts_opened is None:
            self._lifecycle_opened_ns = None
            return
        if ts_opened != self._lifecycle_opened_ns:
            self._lifecycle_opened_ns = ts_opened
            self._lifecycle_start_ns = now_ns
            self._reduce_only_refused = False
            self._refused_close_ids.clear()

    @property
    def lifecycle_start_ns(self) -> int | None:
        """When the position now held began; None before one was seen."""
        return self._lifecycle_start_ns

    # Escape hatch for a venue that refuses reduce-only on a position that is really
    # there. Kept separate from the reject count above, because that count also rises on
    # rejections whose reason is unknown, and an unknown reason is not evidence.

    def record_reduce_only_refusal(self, order_id: ClientOrderId | None = None) -> bool:
        """Return true only for a new refusal after another distinct order was refused.

        Evidence without an order id can inform the close form but cannot justify
        withdrawing protection. A replay cannot justify a withdrawal either.
        """
        self._reduce_only_refused = True
        if order_id is None or order_id in self._refused_close_ids:
            return False
        self._refused_close_ids.add(order_id)
        return len(self._refused_close_ids) > 1

    @property
    def reduce_only_refused(self) -> bool:
        """Whether reduce-only was refused for the position currently open: a refusal
        recorded in an earlier lifecycle is not evidence about this one."""
        return self._reduce_only_refused

    def mark_plain_close_submitted(self) -> None:
        """Record that the one permitted plain close order has gone out."""
        self._plain_close_submitted = True

    def plain_close_withheld(self) -> None:
        """The plain close never left the process, so the one attempt is still there."""
        self._plain_close_submitted = False

    @property
    def plain_close_submitted(self) -> bool:
        """Whether the single plain close attempt has already been made.

        A plain close can open a reverse position, so it is one attempt per position,
        not one per bar: every later bar still emits an exit while the position looks
        open, and repeating an order that no longer has anything to reduce is how a
        stale view becomes a new position.
        """
        return self._plain_close_submitted

    @property
    def close_reject_count(self) -> int:
        """Consecutive close-order rejects since the last confirmed position close."""
        return self._close_reject_count

    def remove_order(self, order_id: ClientOrderId) -> None:
        """Remove an order ID from tracking."""
        if order_id in self._sl_order_ids:
            self._sl_order_ids.remove(order_id)
        if order_id in self._tp_order_ids:
            self._tp_order_ids.remove(order_id)
        if order_id in self._close_order_ids:
            self._close_order_ids.remove(order_id)
        if order_id in self._exchange_sl_order_ids:
            self._exchange_sl_order_ids.remove(order_id)
        self._protection_quantities.pop(order_id, None)
        self._submission_unknown.discard(order_id)
        self._at_loss_bound.discard(order_id)
        if self._entry_order_id is not None and self._entry_order_id == order_id:
            self.clear_entry_order()

    def mark_at_loss_bound(self, order_id: ClientOrderId) -> None:
        """This stop was placed where the position has lost ``max_loss_pct``."""
        self._at_loss_bound.add(order_id)

    def at_loss_bound(self, order_id: ClientOrderId) -> bool:
        return order_id in self._at_loss_bound

    def mark_submission_unknown(self, order_id: ClientOrderId) -> None:
        """The submission of a tracked protective order raised, and whether it left could
        not be read: it stays tracked until the cache can say."""
        self._submission_unknown.add(order_id)

    def submission_unknown(self, order_id: ClientOrderId) -> bool:
        """Whether it is still to be judged if ``order_id`` left."""
        return order_id in self._submission_unknown

    def submission_judged(self, order_id: ClientOrderId) -> None:
        """The cache holds ``order_id``: it left, or may have, and counts as any other."""
        self._submission_unknown.discard(order_id)

    @property
    def sl_order_id(self) -> ClientOrderId | None:
        """Get the newest stop-loss lot for legacy single-order callers."""
        return self._sl_order_ids[-1] if self._sl_order_ids else None

    @property
    def sl_order_ids(self) -> list[ClientOrderId]:
        """Get all owned stop-loss lots."""
        return self._sl_order_ids.copy()

    @property
    def tp_order_ids(self) -> list[ClientOrderId]:
        """Get a copy of take profit order IDs."""
        return self._tp_order_ids.copy()

    @property
    def close_order_ids(self) -> list[ClientOrderId]:
        """Get the closes this strategy has sent and not yet seen settled."""
        return self._close_order_ids.copy()

    @property
    def protection_order_ids(self) -> set[ClientOrderId]:
        """Every protective lot this strategy has out: stops and take-profits."""
        return {*self._sl_order_ids, *self._exchange_sl_order_ids, *self._tp_order_ids}

    @property
    def exchange_sl_order_id(self) -> ClientOrderId | None:
        """Get the newest exchange-managed stop lot for legacy callers."""
        return self._exchange_sl_order_ids[-1] if self._exchange_sl_order_ids else None

    @property
    def exchange_sl_order_ids(self) -> list[ClientOrderId]:
        """Get all owned exchange-managed stop lots."""
        return self._exchange_sl_order_ids.copy()

    def protection_quantity_for(self, order_id: ClientOrderId) -> Decimal:
        """Return the quantity assigned to an owned protective order."""
        return self._protection_quantities.get(order_id, Decimal("0"))

    def protected_quantity(self, *, exchange_managed: bool) -> Decimal:
        """Return total tracked stop quantity for the selected protection family."""
        order_ids = self._exchange_sl_order_ids if exchange_managed else self._sl_order_ids
        return sum(
            (self.protection_quantity_for(order_id) for order_id in order_ids),
            start=Decimal("0"),
        )

    @property
    def entry_order_id(self) -> ClientOrderId | None:
        """Get the pending entry order ID."""
        return self._entry_order_id

    @property
    def entry_side(self) -> int:
        """Direction of the pending entry order (1=long, -1=short, 0=none)."""
        return self._entry_side

    @property
    def entry_filled_quantity(self) -> Decimal:
        """Cumulative source-order fill quantity observed so far."""
        return self._entry_filled_quantity

    @property
    def entry_protected_quantity(self) -> Decimal:
        """Cumulative target-direction exposure assigned protective lots."""
        return self._entry_protected_quantity

    @property
    def has_pending_orders(self) -> bool:
        """Check if any orders are being tracked."""
        return (
            len(self._sl_order_ids) > 0
            or len(self._tp_order_ids) > 0
            or len(self._exchange_sl_order_ids) > 0
            or self._entry_order_id is not None
        )


# Stale-order sweep thresholds:
# cancel_all_orders() during reversal is fire-and-forget — a venue failure
# (e.g. demo-fapi transport error) leaves the old SL resting with no retry,
# while the tracker has already been cleared. The per-bar sweep reconciles
# cache state and cancels orphaned orders that can only reduce, only when their
# stale state is provable without assuming that every account order belongs to
# this strategy.
STALE_ORDER_MIN_AGE_NS: int = 30_000_000_000  # 30s — don't race in-flight orders
STALE_SWEEP_RETRY_COOLDOWN_NS: int = 120_000_000_000  # 120s — per-order cancel rate guard


def is_stale_order(
    order: Order,
    *,
    position_is_long: bool | None,
    tracked_ids: set[ClientOrderId],
    sl_is_tracked: bool,
    now_ns: int,
    cash_account: bool | None,
    strategy_id: object,
    min_age_ns: int = STALE_ORDER_MIN_AGE_NS,
) -> bool:
    """Classify whether an open order is a stale orphan that should be cancelled.

    Scope: orders that can only reduce (``order_only_reduces``) -- reduce-only
    orders, and on a cash account this strategy's own sells, since a cash account's
    stops and exits go out without the flag. Pending entry orders are managed by
    SignalExecutionCoordinator._cancel_pending_entry_order(). With the account
    unreadable only the flag counts: better to leave an orphan than to cancel a
    plain order without knowing what it is.

    Rules:
    - tracked by OrderTracker or younger than min_age_ns -> keep (in-flight)
    - no open position -> any untracked order in scope is an orphan -> cancel
    - wrong side (cannot reduce the current position) -> cancel
      (the reversal-orphan case: position flipped, old SL side is now invalid)
    - protective-side orders in scope are kept even when untracked. Venue streams
      are account-wide and another deployment may own them; without an explicit owner
      token, treating a second protective stop as a duplicate can cancel a sibling
      instance's only protection. Once flat or reversed, the rules above prove it stale.

    Args:
        order: Open order (duck-typed: client_order_id, side, order_type,
            is_reduce_only, strategy_id, ts_init)
        position_is_long: Direction of the open position, None when flat
        tracked_ids: client_order_ids currently tracked by OrderTracker
        sl_is_tracked: Whether the tracker holds an SL (sl or exchange_sl)
        now_ns: Current timestamp (ns)
        cash_account: Whether the account is a cash account; None when unreadable
        strategy_id: This strategy's id, consulted on a cash account only
        min_age_ns: Minimum order age before it may be swept

    Returns:
        True when the order should be cancelled as a stale orphan
    """
    if not order_only_reduces(order, cash_account=cash_account, strategy_id=strategy_id):
        return False
    if order.client_order_id in tracked_ids:
        return False
    if now_ns - order.ts_init < min_age_ns:
        return False
    if position_is_long is None:
        return True
    protective_side = OrderSide.SELL if position_is_long else OrderSide.BUY
    if order.side != protective_side:
        return True
    return False


def minimum_scaled_quantity(instrument: Instrument) -> Decimal:
    """The first whole size step meeting the instrument's quantity minimum."""
    step = instrument.size_increment.as_decimal()
    minimum = read_tradable_minimum(instrument).quantity
    return step * (minimum / step).to_integral_value(rounding=ROUND_UP)


def is_reduce_only_stop(order: Order) -> bool:
    """An exchange guard may be visible before the restarted tracker knows its id."""
    return order.is_reduce_only and order.order_type in (
        OrderType.STOP_MARKET,
        OrderType.STOP_LIMIT,
        OrderType.TRAILING_STOP_MARKET,
        OrderType.TRAILING_STOP_LIMIT,
    )


def align_stop_price_to_tick(price: Decimal, tick_size: Decimal, side: OrderSide) -> Decimal:
    """
    Align stop trigger price to tick size.

    For stop orders, we want to trigger earlier (more conservative):
    - SELL stop (closing long): round DOWN so stop triggers earlier
    - BUY stop (closing short): round UP so stop triggers earlier

    Args:
        price: The stop trigger price to align
        tick_size: The tick size (price increment)
        side: Order side (the stop order side, not position direction)

    Returns:
        Price aligned to tick size
    """
    if side == OrderSide.SELL:
        # Round down for SELL stop - triggers earlier when price falls
        return (price / tick_size).quantize(Decimal("1"), rounding=ROUND_DOWN) * tick_size
    else:
        # Round up for BUY stop - triggers earlier when price rises
        return (price / tick_size).quantize(Decimal("1"), rounding=ROUND_UP) * tick_size


def align_limit_price_to_tick(price: Decimal, tick_size: Decimal, side: OrderSide) -> Decimal:
    """
    Align limit price to tick size.

    For limit orders (take profit):
    - SELL limit: round UP (want to receive more)
    - BUY limit: round DOWN (willing to pay less)

    Args:
        price: The limit price to align
        tick_size: The tick size (price increment)
        side: Order side

    Returns:
        Price aligned to tick size
    """
    if side == OrderSide.SELL:
        return (price / tick_size).quantize(Decimal("1"), rounding=ROUND_UP) * tick_size
    else:
        return (price / tick_size).quantize(Decimal("1"), rounding=ROUND_DOWN) * tick_size


class StopLossSubmitter:
    """
    Create stop loss orders for open positions.

    Uses OrderPriceCalculator to determine stop price based on
    fixed percentage or ATR-based calculations.

    Attributes:
        _order_factory: Nautilus order factory for creating orders
        _cache: Nautilus cache for accessing instruments
        _log: Logger for error/info messages
        _order_calculator: Calculator for stop loss prices
    """

    def __init__(
        self,
        order_factory: OrderFactory,
        cache: Cache,
        log: Logger,
        order_calculator: OrderPriceCalculator,
    ) -> None:
        """
        Initialize with Nautilus components.

        Args:
            order_factory: Nautilus order factory
            cache: Nautilus cache for instrument lookup
            log: Logger instance
            order_calculator: Calculator for stop loss prices
        """
        self._order_factory = order_factory
        self._cache = cache
        self._log = log
        self._order_calculator = order_calculator

    def create_order(
        self,
        instrument_id: InstrumentId,
        signal: Signal,
        entry_price: Decimal,
        atr: Decimal | None,
        position: Position,
        tags: list[str] | None = None,
        quantity: Quantity | Decimal | None = None,
    ) -> Order | None:
        """
        Create stop loss order.

        Calculates stop price using order_calculator and creates a stop market order.
        - Long position -> OrderSide.SELL stop
        - Short position -> OrderSide.BUY stop

        Args:
            instrument_id: The instrument to trade
            signal: Trading signal with direction
            entry_price: Entry price for the position (Decimal)
            atr: Current ATR value (Decimal, required for ATR-based stops)
            position: Open position to protect

        Returns:
            Stop market order or None if price is None or instrument not found
        """
        # Calculate stop price
        stop_price = self._order_calculator.calculate_stop_loss(
            entry_price=entry_price,
            direction=signal.direction,
            atr=atr,
        )

        if stop_price is None:
            return None

        # Determine side from signal direction (not position, which may be from previous trade)
        is_long = signal.direction == SignalDirection.ENTER_LONG
        side = OrderSide.SELL if is_long else OrderSide.BUY

        return self.create_order_from_price(
            instrument_id=instrument_id,
            side=side,
            quantity=position.quantity if quantity is None else quantity,
            stop_price=stop_price,
            tags=tags,  # pass-through signal_id tag
        )

    def create_order_from_price(
        self,
        instrument_id: InstrumentId,
        side: OrderSide,
        quantity: Quantity | Decimal,
        stop_price: Decimal,
        tags: list[str] | None = None,
        client_order_id: ClientOrderId | None = None,
    ) -> Order | None:
        """Build a protective stop-market order at a given (pre-computed) stop price.

        A shared order-building primitive that separates price calculation from order
        construction: each caller computes its own price (``create_order`` uses the
        order_calculator; break-even uses entry; safety uses max_loss_pct), and the
        construction part (instrument lookup + side-aware tick alignment + stop_market in
        the form ``read_order_form`` decides: reduce-only, plain on a cash account) is
        unified here. Removes the break-even/safety SL inconsistency of
        hand-rolling ``order_factory.stop_market``.

        Args:
            instrument_id: The instrument
            side: Stop order side (SELL protects a long / BUY protects a short)
            quantity: Stop quantity (usually position.quantity)
            stop_price: Pre-computed trigger price (not yet aligned)
            tags: Pass-through signal_id tag
            client_order_id: The order's id when the caller names it; else the
                factory's next one

        Returns:
            Stop market order; None when the instrument is missing.
        """
        instrument = self._cache.instrument(instrument_id)
        if instrument is None:
            self._log.error(f"Instrument not found: {instrument_id}")
            return None

        tick_size = Decimal(str(instrument.price_increment))
        aligned_stop_price = align_stop_price_to_tick(stop_price, tick_size, side)
        # make_qty is idempotent on Quantity and normalises Decimal to the
        # instrument's size precision, so it applies unconditionally.
        order_quantity = instrument.make_qty(quantity)

        return self._order_factory.stop_market(
            instrument_id=instrument_id,
            order_side=side,
            quantity=order_quantity,
            trigger_price=Price(cast(float, aligned_stop_price), instrument.price_precision),
            time_in_force=TimeInForce.GTC,
            reduce_only=read_order_form(self._cache, instrument_id, self._log.warning).reduce_only,
            tags=tags,
            client_order_id=client_order_id,
        )


# Binance Futures callbackRate is bounded to [0.1%, 10%]; with offset in
# BASIS_POINTS, callbackRate = trailing_offset_bps / 100 = trailing_pct × 100,
# so trailing_pct must be in [0.001, 0.10] (adapters/binance
# execution.py:986-992 + common/constants.py:30-31). Out-of-range configs are
# rejected fail-fast (no silent clamp) — prefer reject over
# mis-configure.
NATIVE_TRAILING_MIN_PCT: Decimal = Decimal("0.001")
NATIVE_TRAILING_MAX_PCT: Decimal = Decimal("0.10")

# trigger_price_type (config) -> nautilus TriggerType. Binance Futures trailing
# accepts only DEFAULT / LAST_PRICE / MARK_PRICE; mark price is the
# default for contract protective orders to avoid last-price wicks.
_TRIGGER_PRICE_TYPE_MAP: dict[str, TriggerType] = {
    "default": TriggerType.DEFAULT,
    "last": TriggerType.LAST_PRICE,
    "mark": TriggerType.MARK_PRICE,
}


class NativeTrailingStopSubmitter:
    """
    Create exchange-managed TrailingStopMarketOrder for open positions.

    Submits a Binance-Futures-managed trailing stop (algo order) that the venue
    tracks server-side, replacing the hand-written per-tick trailing loop that
    was the reduce-only flood source. Fixed-percentage trailing only:

    - offset is BASIS_POINTS: ``trailing_offset = trailing_pct × 10000`` (bps),
      i.e. ``callbackRate = trailing_pct × 100`` (%).
    - callbackRate fail-fast: ``trailing_pct`` must be within [0.001, 0.10];
      out-of-range configs are rejected (returns None, logs error) rather than
      silently clamped.
    - ``activation_price`` is computed explicitly from entry
      (``entry × (1 ± activation_pct)``, tick-aligned) because the Binance
      adapter does NOT enforce it.
    - ``trigger_price`` is never passed (the adapter rejects it,
      INVALID_TRIGGER_PRICE); orders are ``reduce_only`` except on a cash account
      (``read_order_form``).

    Note: parameter mapping from the hand-written
    ``TrailingStopManager`` is static; behavioral equivalence (activation-window,
    gap-through, long/short, LAST vs MARK) is gated on the empirical test matrix
    and NOT asserted here.

    Attributes:
        _order_factory: Nautilus order factory for creating orders
        _cache: Nautilus cache for accessing instruments
        _log: Logger for error/info messages
    """

    def __init__(self, order_factory: OrderFactory, cache: Cache, log: Logger) -> None:
        """
        Initialize with Nautilus components.

        Args:
            order_factory: Nautilus order factory
            cache: Nautilus cache for instrument lookup
            log: Logger instance
        """
        self._order_factory = order_factory
        self._cache = cache
        self._log = log

    def create_order(
        self,
        instrument_id: InstrumentId,
        signal: Signal,
        entry_price: Decimal,
        position: Position,
        trailing_cfg: StopLossTrailingConfig,
        tags: list[str] | None = None,
        quantity: Quantity | Decimal | None = None,
    ) -> Order | None:
        """
        Create an exchange-managed trailing stop market order.

        - Long position  -> OrderSide.SELL trailing stop
        - Short position -> OrderSide.BUY trailing stop

        Args:
            instrument_id: The instrument to trade
            signal: Trading signal with direction (used for side)
            entry_price: Entry price of the position (Decimal), used to derive
                activation_price
            position: Open position to protect (provides quantity)
            trailing_cfg: StopLossTrailingConfig-like object with
                ``trailing_pct``, ``activation_pct``, ``trigger_price_type``
            tags: Optional order tags (e.g. signal_id tag)

        Returns:
            TrailingStopMarketOrder, or None if trailing_pct is out of range
            (fail-fast) or the instrument is not found.
        """
        # fail-fast: callbackRate boundary (no silent clamp — prefer reject)
        trailing_pct = Decimal(str(trailing_cfg.trailing_pct))
        if trailing_pct < NATIVE_TRAILING_MIN_PCT or trailing_pct > NATIVE_TRAILING_MAX_PCT:
            self._log.error(
                f"native_trailing: trailing_pct={trailing_pct} out of Binance callbackRate "
                f"range [0.1%, 10%] (trailing_pct must be in [0.001, 0.10]); rejecting order "
                f"(fail-fast, no silent clamp)"
            )
            return None

        instrument = self._cache.instrument(instrument_id)
        if instrument is None:
            self._log.error(f"Instrument not found: {instrument_id}")
            return None

        # Side from signal direction (not position, which may be from a prior trade)
        is_long = signal.direction == SignalDirection.ENTER_LONG
        side = OrderSide.SELL if is_long else OrderSide.BUY

        # offset in BASIS_POINTS: trailing_pct × 10000 bps
        trailing_offset = trailing_pct * Decimal("10000")

        # activation_price = entry × (1 ± activation_pct), tick-aligned
        activation_pct = Decimal(str(trailing_cfg.activation_pct))
        entry = Decimal(str(entry_price))
        if is_long:
            raw_activation = entry * (Decimal("1") + activation_pct)
        else:
            raw_activation = entry * (Decimal("1") - activation_pct)
        tick_size = Decimal(str(instrument.price_increment))
        aligned_activation = align_stop_price_to_tick(raw_activation, tick_size, side)
        activation_price = Price(cast(float, aligned_activation), instrument.price_precision)

        # trigger_type: mark/last/default, fall back to MARK_PRICE on unknown value
        trigger_price_type = str(trailing_cfg.trigger_price_type).lower()
        trigger_type = _TRIGGER_PRICE_TYPE_MAP.get(trigger_price_type)
        if trigger_type is None:
            self._log.warning(
                f"native_trailing: invalid trigger_price_type={trigger_price_type!r}; "
                f"falling back to MARK_PRICE (allowed: default/last/mark)"
            )
            trigger_type = TriggerType.MARK_PRICE

        protection_quantity = position.quantity if quantity is None else quantity
        order_quantity = instrument.make_qty(protection_quantity)

        return self._order_factory.trailing_stop_market(
            instrument_id=instrument_id,
            order_side=side,
            quantity=order_quantity,
            trailing_offset=trailing_offset,
            activation_price=activation_price,
            trigger_type=trigger_type,
            trailing_offset_type=TrailingOffsetType.BASIS_POINTS,
            time_in_force=TimeInForce.GTC,
            reduce_only=read_order_form(self._cache, instrument_id, self._log.warning).reduce_only,
            tags=tags,  # signal_id tag passthrough
        )


class TakeProfitSubmitter:
    """
    Create take profit orders for open positions.

    Supports both single take profit orders and scaled exits
    at multiple price levels.

    Attributes:
        _order_factory: Nautilus order factory for creating orders
        _cache: Nautilus cache for accessing instruments
        _log: Logger for error/info messages
        _order_calculator: Calculator for take profit prices
    """

    def __init__(
        self,
        order_factory: OrderFactory,
        cache: Cache,
        log: Logger,
        order_calculator: OrderPriceCalculator,
    ) -> None:
        """
        Initialize with Nautilus components.

        Args:
            order_factory: Nautilus order factory
            cache: Nautilus cache for instrument lookup
            log: Logger instance
            order_calculator: Calculator for take profit prices
        """
        self._order_factory = order_factory
        self._cache = cache
        self._log = log
        self._order_calculator = order_calculator

    def create_single_order(
        self,
        instrument_id: InstrumentId,
        signal: Signal,
        entry_price: Decimal,
        atr: Decimal | None,
        stop_loss: Decimal | None,
        position: Position,
        tags: list[str] | None = None,
        quantity: Quantity | Decimal | None = None,
        price: Decimal | None = None,
    ) -> Order | None:
        """
        Create single take profit limit order.

        Calculates TP price using order_calculator and creates a limit order.
        - Long position -> OrderSide.SELL limit
        - Short position -> OrderSide.BUY limit

        Args:
            instrument_id: The instrument to trade
            signal: Trading signal with direction
            entry_price: Entry price for the position (Decimal)
            atr: Current ATR value (Decimal, for ATR-based TP)
            stop_loss: Stop loss price (Decimal, for risk/reward calculation)
            position: Open position to take profit on
            price: Where to take it, if that is known already; otherwise it is computed

        Returns:
            Limit order or None if price is None or instrument not found
        """
        # Calculate take profit price
        tp_price = price
        if tp_price is None:
            tp_price = self._order_calculator.calculate_take_profit(
                entry_price=entry_price,
                direction=signal.direction,
                atr=atr,
                stop_loss=stop_loss,
            )

        if tp_price is None:
            return None

        # Get instrument for price precision
        instrument = self._cache.instrument(instrument_id)
        if instrument is None:
            self._log.error(f"Instrument not found: {instrument_id}")
            return None

        # Determine side from signal direction (not position, which may be from previous trade)
        is_long = signal.direction == SignalDirection.ENTER_LONG
        side = OrderSide.SELL if is_long else OrderSide.BUY

        # Align take profit price to tick size
        tick_size = Decimal(str(instrument.price_increment))
        aligned_tp_price = align_limit_price_to_tick(tp_price, tick_size, side)
        protection_quantity = position.quantity if quantity is None else quantity
        order_quantity = instrument.make_qty(protection_quantity)

        return self._order_factory.limit(
            instrument_id=instrument_id,
            order_side=side,
            quantity=order_quantity,
            price=Price(cast(float, aligned_tp_price), instrument.price_precision),
            time_in_force=TimeInForce.GTC,
            reduce_only=read_order_form(self._cache, instrument_id, self._log.warning).reduce_only,
            tags=tags,  # pass-through signal_id tag
        )

    def create_scaled_orders(
        self,
        instrument_id: InstrumentId,
        signal: Signal,
        entry_price: Decimal,
        position: Position,
        scaled_config: ScaledTakeProfitConfig,
        tags: list[str] | None = None,
        quantity: Quantity | Decimal | None = None,
    ) -> list[Order]:
        """
        Create scaled take profit orders at multiple price levels.

        Creates multiple limit orders, each closing a portion of the position
        at progressively better prices.

        scaled_config should have:
        - levels: int (number of levels)
        - level_1, level_2, level_3: objects with target_pct, exit_pct

        For each level up to `levels`:
        - Calculate TP price: entry * (1 + target_pct) for long, (1 - target_pct) for short
        - Floor each share to the venue step. The final level takes only the
          unallocated portion of the plan, including any earlier rounding.

        Args:
            instrument_id: The instrument to trade
            signal: Trading signal with direction
            entry_price: Entry price for the position (Decimal)
            position: Open position to take profit on
            scaled_config: Configuration with level details

        Returns:
            List of limit orders (may be empty if instrument not found)
        """
        # Get instrument for price precision
        instrument = self._cache.instrument(instrument_id)
        if instrument is None:
            self._log.error(f"Instrument not found: {instrument_id}")
            return []

        is_long = signal.direction == SignalDirection.ENTER_LONG
        side = OrderSide.SELL if is_long else OrderSide.BUY
        total_qty = Decimal(str(position.quantity if quantity is None else quantity))

        # Get tick size for price alignment
        tick_size = Decimal(str(instrument.price_increment))

        # Build list from individual level fields
        scaled_levels = [
            scaled_config.level_1,
            scaled_config.level_2,
            scaled_config.level_3,
        ][: scaled_config.levels]

        # Validate target_pct ascending order
        prev_target = Decimal("0")
        for i, level in enumerate(scaled_levels, start=1):
            target_pct = Decimal(str(level.target_pct))
            if target_pct <= prev_target:
                self._log.error(
                    f"Invalid scaled TP: level_{i} target_pct ({target_pct}) "
                    f"must be > level_{i - 1} ({prev_target})"
                )
                return []
            prev_target = target_pct

        form = read_order_form(self._cache, instrument_id, self._log.warning)
        orders: list[Order] = []
        # Use the same accounting as tick exits. Each limit remains capable
        # of filling while we build the next one, including for partial entries.
        ladder = ScaledExitLadder.from_specs(
            [
                {
                    "target_pct": Decimal(str(level.target_pct)),
                    "exit_pct": Decimal(str(level.exit_pct)),
                }
                for level in scaled_levels
            ]
        )
        ladder.extend_base(total_qty)
        step = instrument.size_increment.as_decimal()
        minimum = minimum_scaled_quantity(instrument)
        for index, tier in enumerate(ladder.levels, start=1):
            target_pct = tier.target_pct
            scale_qty = floor_to_step(ladder.planned_exit_quantity(index, total_qty), step)
            if scale_qty < minimum:
                continue

            # Calculate price based on direction
            if is_long:
                tp_price = entry_price * (1 + target_pct)
            else:
                tp_price = entry_price * (1 - target_pct)

            # Align take profit price to tick size
            aligned_tp_price = align_limit_price_to_tick(tp_price, tick_size, side)

            order = self._order_factory.limit(
                instrument_id=instrument_id,
                order_side=side,
                quantity=instrument.make_qty(scale_qty),
                price=Price(cast(float, aligned_tp_price), instrument.price_precision),
                time_in_force=TimeInForce.GTC,
                reduce_only=form.reduce_only,
                tags=tags,  # pass-through signal_id tag
            )
            orders.append(order)
            ladder.record_dispatch(index, scale_qty)

        return orders
