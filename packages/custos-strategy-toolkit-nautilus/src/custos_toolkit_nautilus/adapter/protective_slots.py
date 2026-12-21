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

from collections import deque
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from enum import Enum

from nautilus_trader.model import ClientOrderId, OrderSide

from custos_toolkit_nautilus.adapter.orders import align_stop_price_to_tick

POSITION_SLOT = "position"
_MAX_SLOT_NAME_LENGTH = 8
# How many finished orders are remembered, so a repeated final report about one is
# still known as a slot order's.
_REMEMBERED_DONE = 256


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


def slot_outer_bound(
    slot: ProtectiveSlot, max_loss_pct: Decimal, tick_size: Decimal, *, is_long: bool
) -> Decimal | None:
    """The loosest stop ``slot`` may carry; None when nothing bounds it yet.

    A slot that carries a bound over a restart knows only that its earlier entries
    averaged no worse than that bound allows: ``bound / (1 - max_loss_pct)`` for a
    long (``1 + max_loss_pct`` for a short). Entries after the restart are averaged
    in at that estimate, which puts the result at or inside the true bound.
    """
    if slot.carried_bound is None:
        average = slot.average_entry
        if average <= 0:
            return None
        return outer_bound(average, max_loss_pct, tick_size, is_long=is_long)
    if slot.entry_quantity <= 0:
        return slot.carried_bound
    factor = Decimal("1") - max_loss_pct if is_long else Decimal("1") + max_loss_pct
    earlier = slot.carried_bound / factor
    total = slot.carried_quantity + slot.entry_quantity
    average = (earlier * slot.carried_quantity + slot.entry_average * slot.entry_quantity) / total
    return outer_bound(average, max_loss_pct, tick_size, is_long=is_long)


def decide_stop(
    *,
    current: Decimal | None,
    requested: Decimal,
    average_entry: Decimal,
    max_loss_pct: Decimal,
    tick_size: Decimal,
    is_long: bool,
    loosen_reason: str | None = None,
    bound: Decimal | None = None,
) -> StopDecision:
    """Decide what a request for ``requested`` does to a slot whose stop is ``current``.

    The outer bound is measured from ``average_entry`` unless ``bound`` gives it.
    """
    if requested <= 0:
        return StopDecision(StopAction.REFUSED, None, reason="stop price must be positive")
    if loosen_reason is not None and not loosen_reason.strip():
        return StopDecision(StopAction.REFUSED, None, reason="a loosening needs a stated reason")

    aligned = align_stop_price_to_tick(requested, tick_size, stop_side(is_long))
    if bound is None and average_entry > 0:
        bound = outer_bound(average_entry, max_loss_pct, tick_size, is_long=is_long)
    if bound is None:
        return StopDecision(StopAction.REFUSED, current, reason="the slot has no entry to bound it")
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
    started_ns: int = 0
    accepted: bool = False
    cancels_sent: int = 0
    next_cancel_ns: int = 0
    # The latest request made while this one was on its way: price and loosen reason.
    queued: tuple[Decimal, str | None] | None = None


@dataclass
class ProtectiveSlot:
    """One slot: the quantity its stops cover, what its own entries cost, its price.

    ``quantity`` is what the slot's stops cover: the whole position for the
    position-wide slot, the part's own fills for a part. ``entry_quantity`` and
    ``entry_average`` are what the slot's own entries filled and still hold; the
    outer bound is measured from that average, so an add made for a part does not
    move the position-wide slot's bound.
    """

    name: str
    kind: SlotKind
    quantity: Decimal = Decimal("0")
    entry_quantity: Decimal = Decimal("0")
    entry_average: Decimal = Decimal("0")
    stop_price: Decimal | None = None
    # Used while the slot has no entries of its own (the position-wide slot of a
    # position opened by part entries only): the position's average.
    fallback_average: Decimal = Decimal("0")
    # A slot reclaimed after a restart: what its entries cost is no longer known, so
    # the price its stop rested at is kept as its bound, for the quantity it held
    # then. It may tighten, never loosen past it.
    carried_bound: Decimal | None = None
    carried_quantity: Decimal = Decimal("0")

    @property
    def average_entry(self) -> Decimal:
        """Volume-weighted entry price of what this slot's own entries filled."""
        if self.entry_quantity > 0:
            return self.entry_average
        return self.fallback_average

    def shrink_own_to(self, quantity: Decimal) -> None:
        """What the slot's own entries hold is now at most ``quantity``; an exit leaves
        the average of what remains as it was."""
        total = self.carried_quantity + self.entry_quantity
        if total <= quantity:
            return
        if self.carried_quantity <= 0:
            self.entry_quantity = quantity
            return
        scale = quantity / total
        self.carried_quantity *= scale
        self.entry_quantity *= scale

    def add_entry(self, quantity: Decimal, price: Decimal) -> None:
        total = self.entry_quantity + quantity
        self.entry_average = (self.entry_average * self.entry_quantity + price * quantity) / total
        self.entry_quantity = total


@dataclass(frozen=True)
class GuardSent:
    """A guard as it was sent. Until the cache has the order, this is all that says what it
    covers, whatever the position has become meanwhile."""

    side: str
    order_type: str
    quantity: Decimal


class ProtectiveSlots:
    """The slots of one instrument's position.

    The position-wide slot's quantity is the position's; a part slot's quantity only
    grows with fills of entries made for it and only shrinks with its own exits, so a
    request can never enlarge what a stop covers.

    An order that no slot owns any more but that may still be live -- a stop of a part
    that is gone, or anything left when the position went flat -- is held as retired
    until the venue says it is done, so a late answer about it is still recognised as
    a slot order. An old stop a replacement has taken over from stays its slot's
    (its fills are the slot's) but is superseded: being cancelled, it covers nothing.
    A finished order is remembered for a while, so a repeated final report about it
    is not mistaken for some other order's.
    """

    def __init__(self) -> None:
        self._position = ProtectiveSlot(POSITION_SLOT, SlotKind.POSITION)
        self._parts: dict[str, ProtectiveSlot] = {}
        # Every order placed for a slot: which slot owns it and the quantity it was
        # placed with. A venue may later change an order's quantity; this is what the
        # slot asked for.
        self._orders: dict[ClientOrderId, tuple[str, Decimal]] = {}
        # Orders no slot owns any more, by the slot that last owned them.
        self._retired: dict[ClientOrderId, str] = {}
        # Stops placed for a quarantined position, and what each was placed for. No slot
        # owns them.
        self._guards: dict[ClientOrderId, GuardSent] = {}
        self._replacements: dict[str, Replacement] = {}
        # Old stops a replacement took over from: still the slot's, being cancelled.
        self.superseded: set[ClientOrderId] = set()
        self._done: deque[ClientOrderId] = deque(maxlen=_REMEMBERED_DONE)
        # The newest price seen and when: a fill or a bar, whichever came last.
        self.last_price: Decimal | None = None
        self.last_price_ns = 0
        # Per slot: when coverage may next be placed again after a refusal, and how
        # many of its stops in a row the venue refused.
        self.repair_deadlines: dict[str, int] = {}
        self.refusals: dict[str, int] = {}
        self.venue_enlargements = 0
        # Fills of slot stops beyond what any slot held: both stops of a part filled
        # while it was being replaced, or a retired stop filled; the excess came out
        # of the rest of the position.
        self.over_reductions = 0
        self.unreclaimed = False
        # A fill took the position through zero and the slots already protect the new one:
        # the report that the old one closed, which follows, is not about them.
        self.close_settled = False
        # The position these slots protect, as numbered in slot order ids, and the
        # sequence the next slot order of it takes. A new position always takes a
        # higher number than the last one.
        self.cycle: int | None = None
        self.next_sequence = 0
        self._last_cycle = -1
        # Per cycle, the lowest sequence it may continue with after a restart.
        self._sequence_floors: dict[int, int] = {}
        # The position as the toolkit counts it from its fills: side, quantity, and
        # what it cost, weighted at each fill's exact price. None for a cost that is
        # not known (a position found after a restart without a record of it).
        self.held_long: bool | None = None
        self.held_quantity = Decimal("0")
        self.held_average: Decimal | None = Decimal("0")
        # A holding found at start that is too small to be a position, signed: the next
        # fill adds to it all the same.
        self.remainder = Decimal("0")

    @property
    def last_cycle(self) -> int:
        """The highest cycle these slots have taken or adopted."""
        return self._last_cycle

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

    def fit_to_position(self, quantity: Decimal, average: Decimal) -> list[str]:
        """The position now holds ``quantity`` at ``average``.

        The position-wide slot covers it all. Parts that together claim more give up
        the difference, latest first (returned by name); the position-wide slot's own
        entries are what remains beside the parts.
        """
        self._position.quantity = quantity
        self._position.fallback_average = average
        shrunk = self.cap_parts_to(quantity)
        parts = sum((p.quantity for p in self._parts.values()), Decimal("0"))
        own = max(quantity - parts, Decimal("0"))
        self._position.shrink_own_to(own)
        return shrunk

    def track_fill(self, *, is_long: bool | None, quantity_after: Decimal, price: Decimal) -> None:
        """A fill left the position at ``quantity_after`` on side ``is_long``.

        A fill that grows the position on its side is weighted into the cost at
        ``price``; an exit leaves the cost as it was; a fill that opens a position, or
        takes it through zero to the other side, starts the cost at ``price``.
        """
        before = self.held_quantity
        self.remainder = Decimal("0")
        if quantity_after <= 0 or is_long is None:
            self.held_long = None
            self.held_quantity = Decimal("0")
            self.held_average = Decimal("0")
            return
        if self.held_long is None or before <= 0 or is_long != self.held_long:
            self.held_long = is_long
            self.held_quantity = quantity_after
            self.held_average = price
            return
        if quantity_after > before and self.held_average is not None:
            added = quantity_after - before
            self.held_average = (self.held_average * before + price * added) / quantity_after
        self.held_quantity = quantity_after

    def restore_held(self, *, is_long: bool, quantity: Decimal, average: Decimal | None) -> None:
        """The position is ``quantity`` on side ``is_long`` at ``average``, as recorded
        elsewhere; None when what it cost is not known."""
        self.held_long = is_long
        self.held_quantity = quantity
        self.held_average = average

    @property
    def held_signed(self) -> Decimal:
        """What is held as counted, a remainder included: positive for a long, negative
        for a short."""
        if self.held_long is None:
            return self.remainder
        return self.held_quantity if self.held_long else -self.held_quantity

    def record_position_fill(self, quantity: Decimal, price: Decimal) -> None:
        """An entry made for the position-wide slot filled ``quantity`` at ``price``."""
        if quantity <= 0:
            raise ValueError(f"fill quantity must be positive, got {quantity}")
        self._position.add_entry(quantity, price)

    def record_part_fill(self, name: str, quantity: Decimal, price: Decimal) -> ProtectiveSlot:
        """An entry made for part slot ``name`` filled ``quantity`` at ``price``."""
        if quantity <= 0:
            raise ValueError(f"fill quantity must be positive, got {quantity}")
        slot = self._parts.get(validate_slot_name(name))
        if slot is None:
            slot = ProtectiveSlot(name, SlotKind.PART)
            self._parts[name] = slot
        slot.quantity += quantity
        slot.add_entry(quantity, price)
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
        slot.quantity = remaining
        slot.shrink_own_to(remaining)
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
        """Forget an order the venue is done with."""
        known = self._orders.pop(order_id, None) is not None
        known = self._retired.pop(order_id, None) is not None or known
        known = self._guards.pop(order_id, None) is not None or known
        self.superseded.discard(order_id)
        if known and order_id not in self._done:
            self._done.append(order_id)

    def is_done(self, order_id: ClientOrderId) -> bool:
        """Whether ``order_id`` was a slot order the venue has finished with."""
        return order_id in self._done

    def see_price(self, price: Decimal, ts_ns: int) -> None:
        if ts_ns >= self.last_price_ns:
            self.last_price = price
            self.last_price_ns = ts_ns

    def retire_order(self, order_id: ClientOrderId) -> None:
        """No slot owns ``order_id`` any more, but the venue may not be done with it."""
        entry = self._orders.pop(order_id, None)
        if entry is not None:
            self._retired[order_id] = entry[0]
        self.superseded.discard(order_id)

    def attach_guard(self, order_id: ClientOrderId, guard: GuardSent) -> None:
        """Record that ``order_id`` was placed for a quarantined position, as ``guard``."""
        self._guards[order_id] = guard

    def is_guard(self, order_id: ClientOrderId) -> bool:
        return order_id in self._guards

    def guard_ids(self) -> list[ClientOrderId]:
        return list(self._guards)

    def guards_sent(self) -> dict[ClientOrderId, GuardSent]:
        """Each guard as it was placed."""
        return dict(self._guards)

    def hold_retired(self, order_id: ClientOrderId) -> None:
        """No slot owns ``order_id`` any more, whether one did or not (a restart finds
        orders no slot knows), and the venue may not be done with it."""
        self._guards.pop(order_id, None)
        self.retire_order(order_id)
        self._retired.setdefault(order_id, POSITION_SLOT)

    def retired_from(self, order_id: ClientOrderId) -> str | None:
        """The slot a retired order last belonged to; None if it is not retired."""
        return self._retired.get(order_id)

    def retired_ids(self) -> list[ClientOrderId]:
        return list(self._retired)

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

    def tracked_order_ids(self) -> list[ClientOrderId]:
        """Every order this bookkeeping answers for: owned, retired, and guards."""
        return [*self._orders, *self._retired, *self._guards]

    def repair_deadline(self, name: str) -> int:
        return self.repair_deadlines.get(name, 0)

    def take_sequence(self, now_ms: int, *, floor: int = -1) -> tuple[int, int]:
        """The cycle and sequence of the next slot order.

        A flat position's first order opens a new cycle, numbered from ``now_ms`` and
        above every earlier one and above ``floor``, the highest cycle the strategy's
        other instruments have taken. The sequence is the milliseconds since the cycle
        began, or one more than the last when that is higher, so it keeps growing
        across a restart that only knows the orders still open.
        """
        if self.cycle is None:
            self.cycle = max(now_ms, self._last_cycle + 1, floor + 1)
            self._last_cycle = self.cycle
            self.next_sequence = 0
        sequence = max(self.next_sequence, now_ms - self.cycle)
        self.next_sequence = sequence + 1
        return self.cycle, sequence

    def adopt_cycle(self, cycle: int, next_sequence: int) -> None:
        """Continue the cycle found on the venue after a restart."""
        self.cycle = cycle
        self.next_sequence = max(next_sequence, self._sequence_floors.get(cycle, 0))
        self._last_cycle = max(self._last_cycle, cycle)

    def raise_numbering(self, *, last_cycle: int, cycle: int | None, next_sequence: int) -> None:
        """Number above what a record kept elsewhere had seen: no new cycle at or below
        ``last_cycle``, and should ``cycle`` be continued, no sequence below
        ``next_sequence``."""
        self._last_cycle = max(self._last_cycle, last_cycle)
        if cycle is not None:
            self._sequence_floors[cycle] = max(self._sequence_floors.get(cycle, 0), next_sequence)

    def restore_part(self, name: str, quantity: Decimal, stop_price: Decimal) -> ProtectiveSlot:
        """A part found on the venue after a restart: its quantity and price are its
        stops'; what its entries cost is unknown, so its stop's price is its bound."""
        slot = ProtectiveSlot(
            validate_slot_name(name),
            SlotKind.PART,
            quantity=quantity,
            stop_price=stop_price,
            carried_bound=stop_price,
            carried_quantity=quantity,
        )
        self._parts[name] = slot
        return slot

    def restore_slot(self, slot: ProtectiveSlot) -> None:
        """A slot as a checkpoint recorded it."""
        if slot.kind is SlotKind.POSITION:
            self._position = slot
        else:
            self._parts[validate_slot_name(slot.name)] = slot

    def clear(self) -> None:
        """The position is flat: every slot retires.

        Owned orders and guards are forgotten; retire the ones still live first. Retired
        orders stay until the venue is done with them. A quarantine is not the slots' to
        end and stays.
        """
        self._position = ProtectiveSlot(POSITION_SLOT, SlotKind.POSITION)
        self._parts.clear()
        self._orders.clear()
        self._guards.clear()
        self._replacements.clear()
        self.superseded.clear()
        self.repair_deadlines.clear()
        self.refusals.clear()
        self.unreclaimed = False
        self.cycle = None
        self.next_sequence = 0
        self.held_long = None
        self.held_quantity = Decimal("0")
        self.held_average = Decimal("0")
