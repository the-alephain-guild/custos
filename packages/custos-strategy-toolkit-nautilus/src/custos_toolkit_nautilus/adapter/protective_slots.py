"""Strategy-priced protective stops, held per slot of a position.

A strategy that prices its own exchange stops declares them through slots. Every
position has exactly one position-wide slot, whose stop covers the whole position
and grows with it. A strategy may add part slots on top: each covers only the
quantity its own entries filled, at its own price. A part slot's stop sits above a
long's position-wide stop (below a short's), so it is the first to trigger and only
takes its own quantity; if it is missing, the position-wide stop still covers it.

This module holds the bookkeeping and the price rules. It places no orders.

Price rules for one request:

- The requested price is aligned to the tick the way every protective stop is.
- It may never be looser than the outer bound, ``average entry x (1 - max_loss_pct)``
  for a long (``1 + max_loss_pct`` for a short). The bound itself is rounded towards
  the tighter side, so alignment can never carry a stop past it. A looser request
  is placed at the bound.
- Once a stop is resting, a request may tighten it. Loosening is refused unless the
  caller states why; a stated loosening is still held to the outer bound.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from enum import Enum

from nautilus_trader.model import ClientOrderId, OrderSide

from custos_toolkit_nautilus.adapter.orders import align_stop_price_to_tick

POSITION_SLOT = "position"
_MAX_SLOT_NAME_LENGTH = 8


class SlotKind(Enum):
    """What quantity a slot's stop covers."""

    POSITION = "position"
    PART = "part"


class StopAction(Enum):
    """What a stop request comes to.

    ``REPLACE`` means the new stop has been placed; the slot carries its price once
    the venue has accepted it. ``QUEUED`` means a replacement is already on its way
    for the slot; the latest queued request runs once it is done.
    """

    PLACE = "place"
    REPLACE = "replace"
    QUEUED = "queued"
    UNCHANGED = "unchanged"
    REFUSED = "refused"


@dataclass(frozen=True)
class StopDecision:
    """The outcome of one stop request, before any order is built."""

    action: StopAction
    price: Decimal | None
    held_to_bound: bool = False
    loosened: bool = False
    reason: str = ""


def validate_slot_name(name: str) -> str:
    """Return ``name`` if it can name a part slot, else raise ``ValueError``.

    Slot names travel inside client order ids, which venues cap in length, so they
    are short, lowercase ASCII letters and digits.
    """
    if name == POSITION_SLOT:
        raise ValueError(f"{POSITION_SLOT!r} names the position-wide slot, not a part slot")
    if not name or len(name) > _MAX_SLOT_NAME_LENGTH:
        raise ValueError(f"slot name must be 1 to {_MAX_SLOT_NAME_LENGTH} characters, got {name!r}")
    if not all(c.isascii() and (c.isdigit() or c.islower()) for c in name):
        raise ValueError(f"slot name must be lowercase ASCII letters and digits, got {name!r}")
    return name


def stop_side(is_long: bool) -> OrderSide:
    """The side of a stop protecting a position on this side."""
    return OrderSide.SELL if is_long else OrderSide.BUY


def outer_bound(
    average_entry: Decimal, max_loss_pct: Decimal, tick_size: Decimal, *, is_long: bool
) -> Decimal:
    """The loosest stop a slot may carry, rounded towards the tighter side."""
    if is_long:
        raw = average_entry * (Decimal("1") - max_loss_pct)
        return (raw / tick_size).quantize(Decimal("1"), rounding=ROUND_UP) * tick_size
    raw = average_entry * (Decimal("1") + max_loss_pct)
    return (raw / tick_size).quantize(Decimal("1"), rounding=ROUND_DOWN) * tick_size


def is_tighter(candidate: Decimal, than: Decimal, *, is_long: bool) -> bool:
    """Whether ``candidate`` would stop the position out sooner than ``than``."""
    return candidate > than if is_long else candidate < than


def decide_stop(
    *,
    current: Decimal | None,
    requested: Decimal,
    average_entry: Decimal,
    max_loss_pct: Decimal,
    tick_size: Decimal,
    is_long: bool,
    loosen_reason: str | None = None,
) -> StopDecision:
    """Decide what a request for ``requested`` does to a slot whose stop is ``current``."""
    if requested <= 0:
        return StopDecision(StopAction.REFUSED, None, reason="stop price must be positive")
    if loosen_reason is not None and not loosen_reason.strip():
        return StopDecision(StopAction.REFUSED, None, reason="a loosening needs a stated reason")

    aligned = align_stop_price_to_tick(requested, tick_size, stop_side(is_long))
    bound = outer_bound(average_entry, max_loss_pct, tick_size, is_long=is_long)
    held_to_bound = is_tighter(bound, aligned, is_long=is_long)
    price = bound if held_to_bound else aligned

    if current is None:
        return StopDecision(StopAction.PLACE, price, held_to_bound=held_to_bound)
    if price == current:
        return StopDecision(StopAction.UNCHANGED, current, held_to_bound=held_to_bound)
    if is_tighter(price, current, is_long=is_long):
        return StopDecision(StopAction.REPLACE, price, held_to_bound=held_to_bound)
    if loosen_reason is None:
        return StopDecision(
            StopAction.REFUSED,
            current,
            held_to_bound=held_to_bound,
            reason=f"{price} is looser than the resting stop {current}",
        )
    return StopDecision(
        StopAction.REPLACE,
        price,
        held_to_bound=held_to_bound,
        loosened=True,
        reason=loosen_reason,
    )


@dataclass
class Replacement:
    """A slot's stop on its way to a new price: the new order first, then the old
    orders cancelled once the venue has accepted the new one."""

    incoming: ClientOrderId
    price: Decimal
    retiring: tuple[ClientOrderId, ...]
    accepted: bool = False
    cancels_sent: int = 0
    next_cancel_ns: int = 0
    # The latest request made while this one was on its way: price and loosen reason.
    queued: tuple[Decimal, str | None] | None = None


@dataclass
class ProtectiveSlot:
    """One slot: the quantity it covers, the price it is protected at, its orders."""

    name: str
    kind: SlotKind
    quantity: Decimal = Decimal("0")
    entry_cost: Decimal = Decimal("0")
    stop_price: Decimal | None = None

    @property
    def average_entry(self) -> Decimal:
        """Volume-weighted entry price of what this slot's own entries filled."""
        if self.quantity <= 0:
            return Decimal("0")
        return self.entry_cost / self.quantity


class ProtectiveSlots:
    """The slots of one instrument's position.

    The position-wide slot's quantity is the position's; a part slot's quantity only
    grows with fills of entries made for it and only shrinks with its own exits, so a
    request can never enlarge what a stop covers.
    """

    def __init__(self) -> None:
        self._position = ProtectiveSlot(POSITION_SLOT, SlotKind.POSITION)
        self._parts: dict[str, ProtectiveSlot] = {}
        # Every order placed for a slot: which slot owns it and the quantity it was
        # placed with. A venue may later change an order's quantity; this is what the
        # slot asked for.
        self._orders: dict[ClientOrderId, tuple[str, Decimal]] = {}
        self._replacements: dict[str, Replacement] = {}
        # Orders a cancel has been sent for and not answered yet.
        self.cancelling: set[ClientOrderId] = set()
        self.venue_enlargements = 0
        # Fills of a part's stops beyond what the part held: two stops of the part
        # both filled while it was being replaced, and the excess came out of the rest.
        self.over_reductions = 0
        self.unreclaimed = False
        self.repair_deadline_ns = 0

    @property
    def position(self) -> ProtectiveSlot:
        return self._position

    @property
    def parts(self) -> dict[str, ProtectiveSlot]:
        return dict(self._parts)

    def slot(self, name: str) -> ProtectiveSlot | None:
        if name == POSITION_SLOT:
            return self._position
        return self._parts.get(name)

    def all_slots(self) -> list[ProtectiveSlot]:
        return [self._position, *self._parts.values()]

    def record_position(self, quantity: Decimal, average_entry: Decimal) -> None:
        """The position now holds ``quantity`` at ``average_entry``."""
        self._position.quantity = quantity
        self._position.entry_cost = quantity * average_entry

    def record_part_fill(self, name: str, quantity: Decimal, price: Decimal) -> ProtectiveSlot:
        """An entry made for part slot ``name`` filled ``quantity`` at ``price``."""
        if quantity <= 0:
            raise ValueError(f"fill quantity must be positive, got {quantity}")
        slot = self._parts.get(validate_slot_name(name))
        if slot is None:
            slot = ProtectiveSlot(name, SlotKind.PART)
            self._parts[name] = slot
        slot.quantity += quantity
        slot.entry_cost += quantity * price
        return slot

    def record_part_exit(self, name: str, quantity: Decimal) -> ProtectiveSlot | None:
        """``quantity`` of part slot ``name`` was closed; retire the slot at zero.

        Returns the slot if it still covers something, else None. The average entry of
        what remains is unchanged by an exit.
        """
        slot = self._parts.get(name)
        if slot is None:
            return None
        remaining = max(slot.quantity - quantity, Decimal("0"))
        if remaining <= 0:
            del self._parts[name]
            return None
        average = slot.average_entry
        slot.quantity = remaining
        slot.entry_cost = remaining * average
        return slot

    def cap_parts_to(self, position_quantity: Decimal) -> list[str]:
        """Shrink part slots that together cover more than the position holds.

        A part stop can only ever close what is there; if the position has become
        smaller than the parts claim (an exit took more than its own part), the latest
        parts give up the difference first. Returns the names that shrank.
        """
        shrunk: list[str] = []
        excess = sum((p.quantity for p in self._parts.values()), Decimal("0")) - position_quantity
        for name in reversed(list(self._parts)):
            if excess <= 0:
                break
            slot = self._parts[name]
            take = min(slot.quantity, excess)
            self.record_part_exit(name, take)
            excess -= take
            shrunk.append(name)
        return shrunk

    def attach_order(self, name: str, order_id: ClientOrderId, quantity: Decimal) -> None:
        """Record that ``order_id`` was placed for slot ``name`` with ``quantity``."""
        self._orders[order_id] = (name, quantity)

    def detach_order(self, order_id: ClientOrderId) -> None:
        self._orders.pop(order_id, None)
        self.cancelling.discard(order_id)

    def replacement(self, name: str) -> Replacement | None:
        return self._replacements.get(name)

    def replacements(self) -> dict[str, Replacement]:
        return dict(self._replacements)

    def begin_replacement(self, name: str, replacement: Replacement) -> None:
        if name in self._replacements:
            raise RuntimeError(f"slot {name} is already being replaced")
        self._replacements[name] = replacement

    def end_replacement(self, name: str) -> Replacement | None:
        return self._replacements.pop(name, None)

    def owner_of(self, order_id: ClientOrderId) -> str | None:
        entry = self._orders.get(order_id)
        return entry[0] if entry is not None else None

    def placed_quantity(self, order_id: ClientOrderId) -> Decimal | None:
        entry = self._orders.get(order_id)
        return entry[1] if entry is not None else None

    def order_ids(self, name: str | None = None) -> list[ClientOrderId]:
        """Orders owned by slot ``name``, or by any slot when ``name`` is None."""
        return [oid for oid, (owner, _) in self._orders.items() if name is None or owner == name]

    def clear(self) -> None:
        """The position is flat: every slot retires and forgets its orders."""
        self._position = ProtectiveSlot(POSITION_SLOT, SlotKind.POSITION)
        self._parts.clear()
        self._orders.clear()
        self._replacements.clear()
        self.cancelling.clear()
        self.unreclaimed = False
        self.repair_deadline_ns = 0
