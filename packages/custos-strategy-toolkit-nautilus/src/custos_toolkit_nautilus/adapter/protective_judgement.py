"""What a restart concludes about an instrument's slot stops, and what it still lacks.

After a restart the venue shows an instrument's position and its open orders; the
checkpoint says what they were when it was last written. An order that ended while the
process was down left no trace, so the two are only compared: everything as recorded
is taken back, and any difference fails closed (``judge``). One case ends differently:
a position that is gone, when the start-up reconciliation is known to have seen the
venue's real state, is a position that closed. An instrument that was flat, is flat and
has nothing resting shows no difference, and nothing has to confirm that.

An instrument that failed closed keeps what rests at the venue. What of its position
no stop covers is given one more stop, a guard (``coverage``, ``guard_for``).

Nothing here reads a cache, sends an order or writes a file: it takes plain values and
returns a conclusion.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum

from custos_toolkit_nautilus.adapter.protective_checkpoint import OrderRecord, SectionRecord
from custos_toolkit_nautilus.adapter.protective_order_ids import (
    SEQUENCE_LIMIT,
    SlotOrderId,
    parse_slot_order_id,
)
from custos_toolkit_nautilus.adapter.protective_slots import (
    POSITION_SLOT,
    is_tighter,
    outer_bound,
)

# How far beyond half a tick two averages may differ and still be the same: the venue's
# own rounding while it computes its average, not a tolerance that grows with the price.
_AVERAGE_MARGIN = Decimal("0.000001")
# What a slot or a guard ever is: a stop, or the exit at the market that takes its place.
_PROTECTIVE_TYPES = frozenset({"STOP_MARKET", "MARKET"})


@dataclass(frozen=True)
class RestingOrder:
    """An order of the instrument the venue is not done with, as the cache has it now."""

    order_id: str
    side: str
    order_type: str
    trigger_price: Decimal | None
    quantity: Decimal
    leaves: Decimal
    reduces: bool
    cancel_pending: bool = False


@dataclass(frozen=True)
class HeldPosition:
    """The open position as the venue reports it. A holding too small to be sold is no
    position: whoever builds this leaves it out."""

    is_long: bool
    quantity: Decimal
    average: Decimal


class Outcome(Enum):
    """What is done with an instrument at the start."""

    FLAT = "flat"
    # A quarantine whose position is confirmed gone and that has nothing resting.
    RELEASE = "release"
    # The position closed while the process was down; what still rests of it goes.
    CLOSED = "closed"
    RESTORE = "restore"
    QUARANTINE = "quarantine"


class Finding(Enum):
    """Why an instrument fails closed."""

    UNREADABLE = "the slot checkpoint found at start cannot be used"
    NO_RECORD = "the slot checkpoint says nothing about it"
    NO_CHECKPOINT = "this run keeps no slot checkpoint to judge it by"
    NEVER_JUDGED = "the start failed before it was judged"
    STILL_QUARANTINED = "it was quarantined before the restart"
    FLAT_UNCONFIRMED = "the venue reports no position and nothing confirms the report"
    STRANGER = "a protective order rests that the checkpoint does not know"
    SIDE_CHANGED = "an order's side is not the one recorded"
    TYPE_CHANGED = "an order's type is not the one recorded"
    TRIGGER_CHANGED = "an order's trigger price is not the one recorded"
    QUANTITY_CHANGED = "an order's quantity is not the one recorded"
    LEAVES_GREW = "an order has more left open than recorded"
    ORDER_GONE = "a recorded order is no longer open"
    LEAVES_SHRANK = "an order filled in part while the process was down"
    INTENT_GONE = "an order written ahead is not open"
    OPENED = "a position is open where the checkpoint has none"
    TURNED = "the position is on the other side"
    POSITION_QUANTITY = "the position's quantity is not the one recorded"
    POSITION_AVERAGE = "the position's average price is not the one recorded"


@dataclass(frozen=True)
class Judgement:
    """The conclusion for one instrument, and what it rests on."""

    outcome: Outcome
    finding: Finding | None = None
    detail: str = ""

    @property
    def reason(self) -> str:
        if self.finding is None:
            return ""
        return f"{self.finding.value} ({self.detail})" if self.detail else self.finding.value


def protective_side(is_long: bool) -> str:
    """The side of an order that reduces a position on this side."""
    return "SELL" if is_long else "BUY"


def _recorded(section: SectionRecord | None) -> dict[str, OrderRecord]:
    if section is None:
        return {}
    return {r.order_id: r for r in (*section.orders, *section.intents, *section.guards)}


def orders_considered(
    orders: Iterable[RestingOrder], section: SectionRecord | None, held: HeldPosition | None
) -> dict[str, RestingOrder]:
    """The orders a judgement looks at, by id: those that only reduce the position held
    (with none held, those that only reduce at all) and those the checkpoint names."""
    known = _recorded(section)
    side = None if held is None else protective_side(held.is_long)
    return {
        order.order_id: order
        for order in orders
        if order.order_id in known or (order.reduces and side in (None, order.side))
    }


def _fail(finding: Finding, detail: str = "") -> Judgement:
    return Judgement(Outcome.QUARANTINE, finding, detail)


def judge(
    section: SectionRecord | None,
    held: HeldPosition | None,
    orders: Iterable[RestingOrder],
    *,
    confirmed: bool,
    readable: bool = True,
) -> Judgement:
    """What the checkpoint's ``section`` and the venue's state now come to.

    ``confirmed`` says that the venue's report of no position is known to be real.
    ``readable`` is False when the checkpoint as a whole could not be read. The first
    difference found is the one named; every difference fails closed alike.
    """
    resting = orders_considered(orders, section, held)
    nothing_there = held is None and not resting
    if not readable:
        return Judgement(Outcome.FLAT) if nothing_there else _fail(Finding.UNREADABLE)
    if section is None:
        return Judgement(Outcome.FLAT) if nothing_there else _fail(Finding.NO_RECORD)
    if section.state == "quarantined":
        if nothing_there and confirmed:
            return Judgement(Outcome.RELEASE)
        return _fail(Finding.STILL_QUARANTINED, section.quarantine_reason or "")
    if held is None:
        # A stop written ahead was for a position that had just opened, whatever the
        # section last committed says.
        if nothing_there and section.state == "flat" and not section.intents:
            return Judgement(Outcome.FLAT)
        return Judgement(Outcome.CLOSED) if confirmed else _fail(Finding.FLAT_UNCONFIRMED)
    difference = _orders_differ(section, resting) or _position_differs(section, held)
    return difference or Judgement(Outcome.RESTORE)


def judge_without_checkpoint(
    held: HeldPosition | None, orders: Iterable[RestingOrder], *, owner: str
) -> Judgement:
    """The same for a run that should keep a checkpoint and was given no directory: with
    a position or a slot order of the strategy's there, nothing says what they are."""
    if held is None and not own_slot_orders(orders, owner):
        return Judgement(Outcome.FLAT)
    return _fail(Finding.NO_CHECKPOINT)


def _orders_differ(
    section: SectionRecord, resting: Mapping[str, RestingOrder]
) -> Judgement | None:
    known = _recorded(section)
    strangers = sorted(set(resting) - set(known))
    if strangers:
        return _fail(Finding.STRANGER, ", ".join(strangers))
    both = [(resting[key], known[key]) for key in sorted(resting)]
    for now, then in both:
        changed = _order_changed(now, then)
        if changed is not None:
            return changed
    for record in (*section.orders, *section.guards):
        if record.order_id not in resting:
            return _fail(Finding.ORDER_GONE, f"{record.order_id}, {record.state}")
    for now, then in both:
        if now.leaves < then.leaves:
            return _fail(
                Finding.LEAVES_SHRANK, f"{now.order_id}: {now.leaves} left of {then.leaves}"
            )
    for record in section.intents:
        if record.order_id not in resting:
            return _fail(Finding.INTENT_GONE, record.order_id)
    return None


def _order_changed(now: RestingOrder, then: OrderRecord) -> Judgement | None:
    if now.side != then.side:
        return _fail(Finding.SIDE_CHANGED, f"{now.order_id}: {now.side}, not {then.side}")
    if now.order_type != then.order_type:
        return _fail(
            Finding.TYPE_CHANGED, f"{now.order_id}: {now.order_type}, not {then.order_type}"
        )
    if now.trigger_price != then.trigger_price:
        return _fail(
            Finding.TRIGGER_CHANGED,
            f"{now.order_id}: {now.trigger_price}, not {then.trigger_price}",
        )
    if now.quantity != then.quantity:
        return _fail(
            Finding.QUANTITY_CHANGED, f"{now.order_id}: {now.quantity}, not {then.quantity}"
        )
    if now.leaves > then.leaves:
        return _fail(Finding.LEAVES_GREW, f"{now.order_id}: {now.leaves} left, not {then.leaves}")
    return None


def _position_differs(section: SectionRecord, held: HeldPosition) -> Judgement | None:
    then = section.position
    if then is None:
        return _fail(Finding.OPENED, str(held.quantity))
    if (then.side == "LONG") != held.is_long:
        return _fail(Finding.TURNED, f"it was {then.side}")
    if then.quantity != held.quantity:
        return _fail(Finding.POSITION_QUANTITY, f"{held.quantity}, not {then.quantity}")
    if then.average is None or then.tick is None:
        return _fail(Finding.POSITION_AVERAGE, f"{held.average}, and none is recorded")
    if not same_average(then.average, held.average, then.tick):
        return _fail(Finding.POSITION_AVERAGE, f"{held.average}, not {then.average}")
    return None


def same_average(recorded: Decimal, reported: Decimal, tick: Decimal) -> bool:
    """Whether the venue's average, rounded to its tick, can be the recorded one."""
    return abs(recorded - reported) <= tick / 2 + tick * _AVERAGE_MARGIN


# ---- what a quarantined position lacks ------------------------------------------------


@dataclass(frozen=True)
class Coverage:
    """What the stops counted cover, and the tightest price among the position-wide
    slot's (None when none of those has one)."""

    quantity: Decimal
    tightest: Decimal | None


class PriceSource(Enum):
    """Where a guard's price comes from."""

    RESTING = "its tightest position-wide stop's price"
    RECORDED = "the stop price recorded for it"
    EMERGENCY = "an emergency price from the position's average"


@dataclass(frozen=True)
class GuardOrder:
    """One more stop for what nothing covers."""

    quantity: Decimal
    price: Decimal
    source: PriceSource


def own_slot_orders(orders: Iterable[RestingOrder], owner: str) -> tuple[OrderRecord, ...]:
    """The strategy's own slot orders among ``orders``, as their ids say: what stands in
    for a record where the checkpoint has none to trust."""
    found: list[OrderRecord] = []
    for order in orders:
        parsed = parse_slot_order_id(order.order_id)
        if parsed is None or parsed.owner != owner:
            continue
        found.append(
            OrderRecord(
                order_id=order.order_id,
                slot=parsed.slot,
                side=order.side,
                order_type=order.order_type,
                trigger_price=order.trigger_price,
                quantity=order.quantity,
                leaves=order.leaves,
                cancel_requested=order.cancel_pending,
            )
        )
    return tuple(sorted(found, key=lambda record: record.order_id))


def coverage(
    orders: Iterable[RestingOrder],
    section: SectionRecord,
    held: HeldPosition,
    *,
    guards: Collection[str] = (),
    leaving: Collection[str] = (),
) -> Coverage:
    """What of ``held`` is covered, by the open quantity of the orders that count.

    An order counts if it is the position-wide slot's or a guard, only reduces, is a stop
    (or a market order: an exit on its way), is on the side that protects the position as it
    is now, and is not on its way out: no cancel was ever asked for it, and it was neither
    replaced nor let go by its slot. ``guards`` names guards the slots know, in the section
    or not yet, ``leaving`` orders known to be going from elsewhere. Whoever names an order
    here, what the section says against it holds.
    """
    recorded = (*section.orders, *section.intents, *section.guards)
    going = {r.order_id for r in recorded if r.cancel_requested or r.state != "live"}
    going.update(leaving)
    guarding = {r.order_id for r in section.guards} | set(guards)
    named = guarding | {
        r.order_id for r in (*section.orders, *section.intents) if r.slot == POSITION_SLOT
    }
    side = protective_side(held.is_long)
    counted: dict[str, RestingOrder] = {
        order.order_id: order
        for order in orders
        if order.order_id in named
        and order.order_id not in going
        and order.reduces
        and order.order_type in _PROTECTIVE_TYPES
        and order.side == side
        and not order.cancel_pending
    }
    tightest: Decimal | None = None
    for key, order in counted.items():
        price = order.trigger_price
        if key in guarding or price is None:
            continue
        if tightest is None or is_tighter(price, tightest, is_long=held.is_long):
            tightest = price
    quantity = sum((order.leaves for order in counted.values()), Decimal("0"))
    return Coverage(quantity, tightest)


def recorded_stop(section: SectionRecord, held: HeldPosition) -> Decimal | None:
    """The position-wide stop price ``section`` has for ``held``; None when it has none for
    it: nothing is recorded, or it is about a position on the other side.

    A section whose position the venue has closed since has no position any more. One on the
    same side opened later is another position, and what the slots say is not about it.

    That is known only of a close the strategy saw. If its stop closed the position while
    nothing ran, and somebody opened one on the same side by hand, the section still has the
    first one, and its stop price is taken for the second. Where the market is past that
    price by then, the stop placed there closes the second position at once.
    """
    then = section.position
    if then is None or (then.side == "LONG") != held.is_long:
        return None
    return next((s.stop_price for s in section.slots if s.name == POSITION_SLOT), None)


def guard_for(
    held: HeldPosition,
    covered: Coverage,
    *,
    recorded: Decimal | None,
    max_loss_pct: Decimal,
    tick_size: Decimal,
) -> GuardOrder | None:
    """The stop that covers what nothing covers; None when nothing is missing.

    It rests at the tightest position-wide stop's price. Without one, at the outer bound
    of the position's average, one tick tighter: that average is rounded to a tick, so
    the bound of the true one may lie a tick inside. It is never looser than the bound
    of the position as a whole, though it can be looser than the slot's own. Where a stop
    price is ``recorded`` for this position (``recorded_stop``) and is tighter than that,
    it is taken instead: that a stop is gone does not give the position more room.
    """
    missing = held.quantity - covered.quantity
    if missing <= 0:
        return None
    if covered.tightest is not None:
        return GuardOrder(missing, covered.tightest, PriceSource.RESTING)
    bound = outer_bound(held.average, max_loss_pct, tick_size, is_long=held.is_long)
    price = bound + tick_size if held.is_long else bound - tick_size
    if recorded is not None and is_tighter(recorded, price, is_long=held.is_long):
        return GuardOrder(missing, recorded, PriceSource.RECORDED)
    return GuardOrder(missing, price, PriceSource.EMERGENCY)


def continue_numbering(
    section: SectionRecord | None, orders: Iterable[RestingOrder], owner: str
) -> tuple[int, int] | None:
    """The cycle a slot order sent now belongs to and the lowest sequence it may take:
    the highest cycle seen in the section or on the venue. None when there is none, or
    when it has no sequence left; a new cycle is opened then."""
    ids: list[SlotOrderId] = []
    for key in (*_recorded(section), *(order.order_id for order in orders)):
        parsed = parse_slot_order_id(key)
        if parsed is not None and parsed.owner == owner:
            ids.append(parsed)
    cycles = [parsed.cycle for parsed in ids]
    if section is not None and section.cycle is not None:
        cycles.append(section.cycle)
    if not cycles:
        return None
    cycle = max(cycles)
    sequence = max(
        0 if section is None else section.next_sequence,
        *(parsed.sequence + 1 for parsed in ids if parsed.cycle == cycle),
        0,
    )
    return None if sequence >= SEQUENCE_LIMIT else (cycle, sequence)


# ---- a fill nothing says what it was for -----------------------------------------------


class FillEffect(Enum):
    """What a fill did to the position, by the position before and after it."""

    ADDED = "added"
    REDUCED = "reduced"
    CLOSED = "closed"
    TURNED = "turned"
    UNCLEAR = "unclear"


def fill_effect(before: Decimal, filled: Decimal, after: Decimal) -> FillEffect:
    """How a fill of ``filled`` took the position from ``before`` to ``after``, all three
    signed (a long and a buy are positive). ``UNCLEAR`` when they do not add up: the
    position before the fill was not known, or something else moved it too."""
    if filled == 0 or before + filled != after:
        return FillEffect.UNCLEAR
    if after == 0:
        return FillEffect.CLOSED
    if before == 0 or (before > 0) == (filled > 0):
        return FillEffect.ADDED
    if (before > 0) == (after > 0):
        return FillEffect.REDUCED
    return FillEffect.TURNED
