"""Slot stops taken back after a restart, from their client order ids alone.

A restart is played the way a cache rebuilt from the venue has it: the slot
bookkeeping is empty, only the orders still open are known, and none of them carries
the tags it was sent with. What survives is the client order id.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS

import pytest
from custos_toolkit_nautilus.adapter.coordinators import (
    OrderReconciler,
    ProtectiveStopCoordinator,
)
from custos_toolkit_nautilus.adapter.protective_order_ids import (
    CYCLE_LIMIT,
    SEQUENCE_LIMIT,
    SlotOrderId,
    owner_token,
    parse_slot_order_id,
)
from custos_toolkit_nautilus.adapter.protective_slots import (
    POSITION_SLOT,
    ProtectiveSlot,
    ProtectiveSlots,
    SlotKind,
    StopAction,
    slot_outer_bound,
)
from nautilus_trader.model import ClientOrderId, OrderSide, OrderType, Price

from tests.toolkit._protective_harness import (
    REGISTERED_RUN,
    accept,
    cancel_confirmed,
    fill,
    fill_entry,
    reject,
    slot_harness,
    stops,
)
from tests.toolkit._strategy_harness import Harness

_SECOND = 1_000_000_000

# ---- the id -----------------------------------------------------------------------------


@pytest.mark.parametrize("slot", [POSITION_SLOT, "a", "addon", "lot2abcd"])
def test_a_slot_order_id_reads_back_what_it_was_made_with(slot: str) -> None:
    made = SlotOrderId(owner_token("Sample-007"), 1_797_000_000_000, 36**7 - 1, slot)
    text = made.encode()
    assert parse_slot_order_id(text) == made
    # The strictest venue the strategy mode trades on takes ASCII letters and digits,
    # fewer than 33 of them.
    assert text.isascii() and text.isalnum()
    assert len(text) <= 29


@pytest.mark.parametrize(
    "text",
    [
        "O-20261220-000001-000-001-1",
        "3f2b8c0d9e1a4b7c8d9e0f1a2b3c4d5e",
        "PSabcd0000000000",  # no slot
        "PSab!d00000000000000position",  # not base 36
        "PSabcd0000000000000aAddon",  # a slot name venues and slots do not take
        "XSabcd00000000000000position",
    ],
)
def test_an_id_that_is_not_a_slot_order_is_not_read_as_one(text: str) -> None:
    assert parse_slot_order_id(text) is None


def test_a_new_position_always_numbers_above_the_last() -> None:
    slots = ProtectiveSlots()
    assert slots.take_sequence(5_000) == (5_000, 0)
    assert slots.take_sequence(5_000) == (5_000, 1)
    slots.clear()
    assert slots.take_sequence(5_000) == (5_001, 0), "flat and open again in the same ms"


def test_slot_orders_carry_their_slot_and_owner_in_the_id() -> None:
    h = slot_harness({"addon": Decimal("104")})
    fill_entry(h, "1")
    h.position.quantity = Decimal("1.5")
    fill_entry(h, "0.5", slot="addon", price="110")
    read = [parse_slot_order_id(str(o.client_order_id)) for o in stops(h)]
    assert [r.slot for r in read if r] == [POSITION_SLOT, "addon"]
    assert {r.owner for r in read if r} == {owner_token(str(h.strategy_id))}
    assert [r.sequence for r in read if r] == [0, 1]


def test_two_instruments_opening_in_the_same_millisecond_never_share_an_id() -> None:
    """Client order ids are unique across the strategy and carry no instrument."""
    h = _registered()
    other = NS(protective_slots=ProtectiveSlots())
    first = h._protective_stops._next_order_id(h.ctx, POSITION_SLOT)
    second = h._protective_stops._next_order_id(other, POSITION_SLOT)
    assert first != second


# ---- the restart ------------------------------------------------------------------------


def _restart(h: Harness) -> None:
    """Start again, a few seconds on, on a cache rebuilt from the venue."""
    h.now_ns += 5 * _SECOND
    h.orders = {oid: o for oid, o in h.orders.items() if o.is_open}
    for order in h.orders.values():
        order.tags = None
    h.ctx.protective_slots = ProtectiveSlots()
    h._protective_stops = ProtectiveStopCoordinator(h)
    h.clock.alerts.clear()
    h.pause.reset_mock()


def _resting(h: Harness, client_order_id: str, quantity: str, price: str) -> NS:
    """A reduce-only sell stop the venue holds, as rebuilt: no tags."""
    order = h.order(
        OrderType.STOP_MARKET,
        client_order_id=ClientOrderId(client_order_id),
        quantity=h.instrument.make_qty(Decimal(quantity)),
        order_side=OrderSide.SELL,
        reduce_only=True,
        trigger_price=Price.from_str(price),
    )
    order.leaves_qty = order.quantity
    order.tags = None
    order.is_open = True
    return order


def _registered(prices: dict[str, Decimal] | None = None) -> Harness:
    return slot_harness(prices, run=REGISTERED_RUN)


def _accept_all(h: Harness) -> None:
    for order in stops(h):
        if not order.is_open and not order.is_closed:
            accept(h, order)


def _open_with_part(h: Harness) -> tuple[NS, NS]:
    """A long of 1 at 100 with a part of 0.5 bought at 110, every stop accepted: the
    position-wide 1 and its 0.5 delta lot at 90, the part's 0.5 at 104."""
    fill_entry(h, "1")
    h.position.quantity = Decimal("1.5")
    h.position.avg_px_open = Decimal("103.333333")
    fill_entry(h, "0.5", slot="addon", price="110")
    h.clock.fire()
    position_stop, part_stop, _delta = stops(h)
    _accept_all(h)
    return position_stop, part_stop


def test_a_restart_takes_back_the_position_stop_and_its_price() -> None:
    h = _registered()
    fill_entry(h, "1")
    (stop,) = stops(h)
    accept(h, stop)
    _restart(h)
    sent = len(h.sent)

    OrderReconciler(h).recover_from_existing_positions()

    slots = h.ctx.protective_slots
    assert not slots.unreclaimed
    h.pause.assert_not_called()
    assert slots.owner_of(stop.client_order_id) == POSITION_SLOT
    assert slots.position.stop_price == Decimal("90.00")
    assert slots.position.quantity == Decimal("1")
    assert len(h.sent) == sent, "covered already; nothing more goes out"
    decision = h._protective_stops.protect(h.ctx, Decimal("95"))
    assert decision.action is StopAction.REPLACE
    accept(h, h.sent[-1])
    assert h.cancelled == [stop.client_order_id]


def test_a_restart_takes_back_a_part_with_its_own_quantity_and_price() -> None:
    h = _registered({"addon": Decimal("104")})
    position_stop, part_stop = _open_with_part(h)
    _restart(h)

    sent = len(h.sent)
    h._protective_stops.reclaim(h.ctx, h.position)

    slots = h.ctx.protective_slots
    assert not slots.unreclaimed
    assert len(h.sent) == sent, "every slot is covered already"
    assert slots.owner_of(position_stop.client_order_id) == POSITION_SLOT
    assert slots.owner_of(part_stop.client_order_id) == "addon"
    addon = slots.slot("addon")
    assert addon is not None
    assert (addon.quantity, addon.stop_price) == (Decimal("0.500"), Decimal("104.00"))
    assert slots.position.quantity == Decimal("1.5")
    # The part stop triggering takes the part's quantity only.
    fill(h, part_stop, "0.5", position_left="1", price="104")
    assert slots.slot("addon") is None
    assert slots.position.quantity == Decimal("1")


def test_with_parts_a_slot_may_tighten_after_a_restart_but_not_loosen() -> None:
    """What the slots' entries cost is not on the venue, so each keeps its stop's price
    as its bound."""
    h = _registered({"addon": Decimal("104")})
    _open_with_part(h)
    _restart(h)
    h._protective_stops.reclaim(h.ctx, h.position)
    sent = len(h.sent)

    loosen = h._protective_stops.protect(h.ctx, Decimal("100"), slot="addon", loosen_reason="x")
    assert loosen.action is StopAction.UNCHANGED
    assert loosen.price == Decimal("104.00")
    loosen = h._protective_stops.protect(h.ctx, Decimal("85"), loosen_reason="window over")
    assert loosen.action is StopAction.UNCHANGED
    assert len(h.sent) == sent
    tighten = h._protective_stops.protect(h.ctx, Decimal("105"), slot="addon")
    assert tighten.action is StopAction.REPLACE


def test_with_parts_the_position_average_does_not_stand_in_for_the_position_slots_own() -> None:
    """A part bought higher lifts the position's average; measured from it, the bound
    would sit above the position-wide stop and move it up after the restart."""
    h = _registered({POSITION_SLOT: Decimal("80"), "addon": Decimal("110")})
    fill_entry(h, "1")
    h.position.quantity = Decimal("2")
    h.position.avg_px_open = Decimal("110")
    fill_entry(h, "1", slot="addon", price="120")
    h.clock.fire()  # the position-wide slot's delta lot for the part's quantity
    _accept_all(h)
    _restart(h)
    sent = len(h.sent)

    h._protective_stops.reclaim(h.ctx, h.position)

    slots = h.ctx.protective_slots
    assert slots.position.stop_price == Decimal("80.00")
    assert slots.replacement(POSITION_SLOT) is None
    assert len(h.sent) == sent


def _part_left_before_the_restart(h: Harness, part_price: str, position_average: str) -> None:
    """A long of 1 at 100 (stop at its 80 bound), a part of 1 bought at ``part_price``
    that has since left through its stop; the venue's average still counts it."""
    fill_entry(h, "1")
    h.position.quantity = Decimal("2")
    h.position.avg_px_open = Decimal(position_average)
    fill_entry(h, "1", slot="part", price=part_price)
    h.clock.fire()
    _accept_all(h)
    part = next(o for o in stops(h) if str(o.client_order_id).endswith("part"))
    fill(h, part, "1", position_left="1", price=part_price)
    assert h.ctx.protective_slots.slot("part") is None


def test_a_part_bought_lower_that_left_does_not_loosen_the_position_bound() -> None:
    h = _registered({POSITION_SLOT: Decimal("80"), "part": Decimal("75")})
    _part_left_before_the_restart(h, "92", "96")
    _restart(h)
    h._protective_stops.reclaim(h.ctx, h.position)

    decision = h._protective_stops.protect(h.ctx, Decimal("50"), loosen_reason="window over")
    assert decision.action is StopAction.UNCHANGED
    assert decision.price == Decimal("80.00"), "the venue's 96 average would allow 76.80"


def test_a_part_bought_higher_that_left_does_not_move_the_position_stop() -> None:
    h = _registered({POSITION_SLOT: Decimal("80"), "part": Decimal("110")})
    _part_left_before_the_restart(h, "120", "110")
    _restart(h)
    sent = len(h.sent)
    h._protective_stops.reclaim(h.ctx, h.position)

    slots = h.ctx.protective_slots
    assert slots.replacement(POSITION_SLOT) is None, "the venue's 110 average gives 88"
    assert len(h.sent) == sent
    assert slots.position.stop_price == Decimal("80.00")


def test_after_a_restart_a_stated_loosening_stops_at_the_resting_price() -> None:
    h = _registered()
    fill_entry(h, "1")
    _accept_all(h)
    _restart(h)
    h._protective_stops.reclaim(h.ctx, h.position)

    decision = h._protective_stops.protect(h.ctx, Decimal("50"), loosen_reason="window over")
    assert decision.action is StopAction.UNCHANGED
    assert decision.price == Decimal("90.00")


def test_an_add_after_a_restart_is_bounded_inside_the_true_bound() -> None:
    """The stop at 90 rested within an 80 bound, so the earlier entry averaged at most
    112.5; an add at 120 is averaged in at that, giving 93 against a true 88."""
    h = _registered()
    fill_entry(h, "1")
    _accept_all(h)
    _restart(h)
    h._protective_stops.reclaim(h.ctx, h.position)
    h.position.quantity = Decimal("2")
    h.position.avg_px_open = Decimal("110")
    fill_entry(h, "1", price="120")

    bound = h._protective_stops._bound(h.ctx, h.ctx.protective_slots.position)
    assert bound == Decimal("93.00")
    assert bound >= Decimal("88.00"), "never looser than the true bound"


def test_after_a_restart_a_short_add_is_bounded_from_above() -> None:
    """A short's 110 stop bounds its earlier entries at 110 / 1.2 = 91.67 at least; an
    add of the same size at 80 averages to 85.83, a bound of 103 (rounded down, the
    tighter side for a short). Were those entries at 91.67, the true bound is 103."""
    slot = ProtectiveSlot(
        "addon",
        SlotKind.PART,
        quantity=Decimal("1"),
        stop_price=Decimal("110"),
        carried_bound=Decimal("110"),
        carried_quantity=Decimal("1"),
    )
    slot.add_entry(Decimal("1"), Decimal("80"))
    bound = slot_outer_bound(slot, Decimal("0.2"), Decimal("0.01"), is_long=False)
    assert bound == Decimal("103.00")


def test_a_reclaimed_part_that_partly_left_averages_an_add_by_what_remains() -> None:
    """The 104 stop bounds the part's earlier entries at 130 at most; half of them left,
    and an add of the same size at 140 averages to 135, a bound of 108."""
    h = _registered({"addon": Decimal("104")})
    _position_stop, part_stop = _open_with_part(h)
    _restart(h)
    h._protective_stops.reclaim(h.ctx, h.position)
    fill(h, part_stop, "0.25", position_left="1.25", price="104")
    h.position.quantity = Decimal("1.5")
    fill_entry(h, "0.25", slot="addon", price="140")

    addon = h.ctx.protective_slots.slot("addon")
    assert addon is not None
    assert h._protective_stops._bound(h.ctx, addon) == Decimal("108.00")


def test_a_partly_filled_part_stop_covers_what_it_has_left() -> None:
    h = _registered({"addon": Decimal("104")})
    _position_stop, part_stop = _open_with_part(h)
    fill(h, part_stop, "0.2", position_left="1.3", price="104")
    _restart(h)
    h._protective_stops.reclaim(h.ctx, h.position)

    addon = h.ctx.protective_slots.slot("addon")
    assert addon is not None
    assert addon.quantity == Decimal("0.300")


def test_stops_covering_more_than_the_position_are_reported_after_a_restart() -> None:
    h = slot_harness()  # nothing declared: the venue is not shown to stop at the position
    fill_entry(h, "1")
    _accept_all(h)
    _restart(h)
    h.position.quantity = Decimal("0.7")  # reduced while down
    h._protective_stops.reclaim(h.ctx, h.position)

    warnings = [str(c.args[0]) for c in h.log.warning.call_args_list]
    assert any("more than the position" in w for w in warnings)


# ---- ids are never used twice -----------------------------------------------------------


def test_an_id_of_a_finished_order_is_not_used_again_after_a_restart() -> None:
    h = _registered()
    fill_entry(h, "1")
    _accept_all(h)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    refused = stops(h)[-1]
    reject(h, refused, "venue busy")
    used = {str(o.client_order_id) for o in h.sent}
    _restart(h)
    h._protective_stops.reclaim(h.ctx, h.position)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    assert str(h.sent[-1].client_order_id) not in used


def test_a_filled_part_stops_id_is_not_used_again_after_a_restart() -> None:
    h = _registered({"addon": Decimal("104")})
    _position_stop, part_stop = _open_with_part(h)
    fill(h, part_stop, "0.5", position_left="1", price="104")
    used = {str(o.client_order_id) for o in h.sent}
    _restart(h)
    h._protective_stops.reclaim(h.ctx, h.position)
    h.position.quantity = Decimal("1.5")
    fill_entry(h, "0.5", slot="addon", price="112")
    assert str(stops(h)[-1].client_order_id) not in used


# ---- where the venue does not replace ---------------------------------------------------


def test_where_nothing_replaces_two_prices_in_a_slot_are_both_kept() -> None:
    """An add that lifted the bound was covered at the bound beside the resting stop;
    that is coverage, not a replacement to finish."""
    h = slot_harness()
    fill_entry(h, "1")
    (first,) = stops(h)
    accept(h, first)
    h.position.quantity = Decimal("2")
    h.position.avg_px_open = Decimal("115")
    fill_entry(h, "1", price="130")
    h.clock.fire()
    added = stops(h)[-1]
    assert added.trigger_price.as_decimal() == Decimal("92.00")
    accept(h, added)
    _restart(h)
    sent = len(h.sent)

    h._protective_stops.reclaim(h.ctx, h.position)

    slots = h.ctx.protective_slots
    assert h.cancelled == []
    assert len(h.sent) == sent
    assert slots.replacement(POSITION_SLOT) is None
    assert slots.position.stop_price == Decimal("90.00")
    assert h._protective_stops._covered(h.ctx, POSITION_SLOT) == Decimal("2.000")


def test_where_nothing_replaces_a_part_keeps_all_its_quantity() -> None:
    h = slot_harness({"addon": Decimal("104")})
    fill_entry(h, "1")
    _accept_all(h)
    h.position.quantity = Decimal("1.5")
    fill_entry(h, "0.5", slot="addon", price="110")
    _accept_all(h)
    h.position.quantity = Decimal("2")
    fill_entry(h, "0.5", slot="addon", price="160")  # bound now 108, above the 104 stop
    h.clock.fire()
    _accept_all(h)
    _restart(h)

    h._protective_stops.reclaim(h.ctx, h.position)

    addon = h.ctx.protective_slots.slot("addon")
    assert addon is not None
    assert (addon.quantity, addon.stop_price) == (Decimal("1.000"), Decimal("104.00"))
    assert h.cancelled == []


def test_a_restart_mid_replacement_finishes_it_and_sends_no_third_stop() -> None:
    h = _registered()
    fill_entry(h, "1")
    (old,) = stops(h)
    accept(h, old)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    new.is_open = True  # accepted on the venue; the process stopped before it heard
    _restart(h)
    sent = len(h.sent)

    h._protective_stops.reclaim(h.ctx, h.position)

    slots = h.ctx.protective_slots
    assert slots.position.stop_price == Decimal("95.00"), "the newest stop's price"
    assert h.cancelled == [old.client_order_id]
    assert len(h.sent) == sent
    assert old.client_order_id in slots.superseded
    cancel_confirmed(h, old)
    assert slots.replacement(POSITION_SLOT) is None
    assert slots.order_ids(POSITION_SLOT) == [new.client_order_id]


def test_a_restart_mid_replacement_of_a_part_finishes_it() -> None:
    h = _registered({"addon": Decimal("104")})
    _position_stop, old = _open_with_part(h)
    h._protective_stops.protect(h.ctx, Decimal("106"), slot="addon")
    new = stops(h)[-1]
    new.is_open = True
    _restart(h)
    sent = len(h.sent)

    h._protective_stops.reclaim(h.ctx, h.position)

    addon = h.ctx.protective_slots.slot("addon")
    assert addon is not None
    assert (addon.quantity, addon.stop_price) == (Decimal("0.500"), Decimal("106.00"))
    assert h.cancelled == [old.client_order_id]
    assert len(h.sent) == sent


def test_stops_left_from_an_earlier_position_are_cancelled_not_adopted() -> None:
    h = _registered()
    fill_entry(h, "1")
    (current,) = stops(h)
    accept(h, current)
    read = parse_slot_order_id(str(current.client_order_id))
    assert read is not None
    earlier = SlotOrderId(read.owner, read.cycle - 1, 7, POSITION_SLOT).encode()
    left = _resting(h, earlier, "3", "70")
    _restart(h)

    h._protective_stops.reclaim(h.ctx, h.position)

    slots = h.ctx.protective_slots
    assert not slots.unreclaimed
    assert slots.position.stop_price == Decimal("90.00")
    assert h.cancelled == [left.client_order_id]
    assert slots.retired_from(left.client_order_id) == POSITION_SLOT
    assert slots.order_ids() == [current.client_order_id]


def test_orders_after_a_restart_continue_the_position_found() -> None:
    h = _registered()
    fill_entry(h, "1")
    accept(h, stops(h)[0])
    found = parse_slot_order_id(str(stops(h)[0].client_order_id))
    _restart(h)
    h._protective_stops.reclaim(h.ctx, h.position)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    after = parse_slot_order_id(str(h.sent[-1].client_order_id))
    assert found is not None and after is not None
    assert after.cycle == found.cycle
    assert after.sequence == 5_000, "five seconds into the position"


def test_quantity_added_while_down_is_covered_at_the_slot_price() -> None:
    h = _registered()
    fill_entry(h, "1")
    accept(h, stops(h)[0])
    _restart(h)
    h.position.quantity = Decimal("1.3")  # a resting entry filled while down
    sent = len(h.sent)

    h._protective_stops.reclaim(h.ctx, h.position)

    delta = h.sent[sent:]
    assert [(o.quantity.as_decimal(), o.trigger_price.as_decimal()) for o in delta] == [
        (Decimal("0.300"), Decimal("90.00"))
    ]


# ---- what fails closed -------------------------------------------------------------------


def _assert_failed_closed(h: Harness, sent: int) -> None:
    assert h.ctx.protective_slots.unreclaimed
    h.pause.assert_called_once()
    assert len(h.sent) == sent
    assert h.cancelled == []
    assert h._protective_stops.protect(h.ctx, Decimal("95")).action is StopAction.REFUSED


def test_a_restart_without_the_position_stop_fails_closed() -> None:
    h = _registered({"addon": Decimal("104")})
    _open_with_part(h)
    for order in stops(h):
        if not str(order.client_order_id).endswith("addon"):
            order.is_open = False
            order.is_closed = True
    _restart(h)
    sent = len(h.sent)
    h._protective_stops.reclaim(h.ctx, h.position)
    _assert_failed_closed(h, sent)


@pytest.mark.parametrize(
    "stranger",
    [
        "O-20261220-000001-000-001-1",
        SlotOrderId("zzzz", 1, 0, POSITION_SLOT).encode(),
    ],
    ids=["no slot id", "another strategy's"],
)
def test_a_protective_stop_that_is_not_its_slot_stop_fails_closed(stranger: str) -> None:
    h = _registered()
    fill_entry(h, "1")
    accept(h, stops(h)[0])
    _resting(h, stranger, "1", "85")
    _restart(h)
    sent = len(h.sent)
    h._protective_stops.reclaim(h.ctx, h.position)
    _assert_failed_closed(h, sent)


def test_a_slot_order_that_is_not_a_resting_stop_fails_closed() -> None:
    h = _registered()
    fill_entry(h, "1")
    accept(h, stops(h)[0])
    found = parse_slot_order_id(str(stops(h)[0].client_order_id))
    assert found is not None
    exit_order = _resting(
        h, SlotOrderId(found.owner, found.cycle, 9, POSITION_SLOT).encode(), "1", "85"
    )
    exit_order.order_type = OrderType.MARKET
    _restart(h)
    sent = len(h.sent)
    h._protective_stops.reclaim(h.ctx, h.position)
    _assert_failed_closed(h, sent)


def test_an_instrument_opening_after_a_restart_numbers_above_every_cycle_found() -> None:
    """Even on a clock that has not moved past the cycle the restart found."""
    h = _registered()
    fill_entry(h, "1")
    accept(h, stops(h)[0])
    found = parse_slot_order_id(str(stops(h)[0].client_order_id))
    assert found is not None
    _restart(h)
    h.now_ns = found.cycle * 1_000_000
    h._protective_stops.reclaim(h.ctx, h.position)
    other = NS(protective_slots=ProtectiveSlots())
    opened = parse_slot_order_id(str(h._protective_stops._next_order_id(other, POSITION_SLOT)))
    assert opened is not None
    assert opened.cycle > found.cycle


def test_a_slot_stop_without_a_trigger_price_fails_closed() -> None:
    h = _registered()
    fill_entry(h, "1")
    accept(h, stops(h)[0])
    stops(h)[0].trigger_price = None
    _restart(h)
    sent = len(h.sent)
    h._protective_stops.reclaim(h.ctx, h.position)
    _assert_failed_closed(h, sent)


@pytest.mark.parametrize(
    ("cycle_at_limit", "sequence"),
    [(False, SEQUENCE_LIMIT - 1), (True, 0)],
    ids=["last sequence", "last cycle"],
)
def test_slot_ids_that_leave_no_successor_fail_closed(cycle_at_limit: bool, sequence: int) -> None:
    h = _registered()
    fill_entry(h, "1")
    first = stops(h)[0]
    found = parse_slot_order_id(str(first.client_order_id))
    assert found is not None
    first.is_closed = True
    cycle = CYCLE_LIMIT - 1 if cycle_at_limit else found.cycle
    _resting(h, SlotOrderId(found.owner, cycle, sequence, POSITION_SLOT).encode(), "1", "90")
    _restart(h)
    sent = len(h.sent)
    h._protective_stops.reclaim(h.ctx, h.position)
    _assert_failed_closed(h, sent)
