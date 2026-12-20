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
    SlotOrderId,
    owner_token,
    parse_slot_order_id,
)
from custos_toolkit_nautilus.adapter.protective_slots import (
    POSITION_SLOT,
    ProtectiveSlots,
    StopAction,
)
from nautilus_trader.model import ClientOrderId, OrderSide, OrderType, Price

from tests.toolkit._protective_harness import (
    REGISTERED_RUN,
    accept,
    cancel_confirmed,
    fill,
    fill_entry,
    slot_harness,
    stops,
)
from tests.toolkit._strategy_harness import Harness

# ---- the id -----------------------------------------------------------------------------


@pytest.mark.parametrize("slot", [POSITION_SLOT, "a", "addon", "lot2abcd"])
def test_a_slot_order_id_reads_back_what_it_was_made_with(slot: str) -> None:
    made = SlotOrderId(owner_token("Sample-007"), 1_797_000_000_000, 1_295, slot)
    text = made.encode()
    assert parse_slot_order_id(text) == made
    # The strictest venue the strategy mode trades on takes ASCII letters and digits,
    # fewer than 33 of them.
    assert text.isascii() and text.isalnum()
    assert len(text) <= 26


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


# ---- the restart ------------------------------------------------------------------------


def _restart(h: Harness) -> None:
    """Start again on a cache rebuilt from the venue."""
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


def _open_with_part(h: Harness) -> tuple[NS, NS]:
    """A long of 1 at 100 with a part of 0.5 bought at 110; both stops accepted."""
    fill_entry(h, "1")
    h.position.quantity = Decimal("1.5")
    h.position.avg_px_open = Decimal("103.333333")
    fill_entry(h, "0.5", slot="addon", price="110")
    position_stop, part_stop = stops(h)
    accept(h, position_stop)
    accept(h, part_stop)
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

    h._protective_stops.reclaim(h.ctx, h.position)

    slots = h.ctx.protective_slots
    assert not slots.unreclaimed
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
    for stop in stops(h):
        accept(h, stop)
    _restart(h)
    sent = len(h.sent)

    h._protective_stops.reclaim(h.ctx, h.position)

    slots = h.ctx.protective_slots
    assert slots.position.stop_price == Decimal("80.00")
    assert slots.replacement(POSITION_SLOT) is None
    assert len(h.sent) == sent


def test_without_parts_the_position_bound_comes_from_the_position_average() -> None:
    h = _registered()
    fill_entry(h, "1")
    accept(h, stops(h)[0])
    _restart(h)
    h._protective_stops.reclaim(h.ctx, h.position)

    decision = h._protective_stops.protect(h.ctx, Decimal("50"), loosen_reason="window over")
    assert decision.action is StopAction.REPLACE
    assert decision.price == Decimal("80.00"), "average 100, max_loss_pct 0.2"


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
    assert (after.cycle, after.sequence) == (found.cycle, found.sequence + 1)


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
    position_stop, _part_stop = _open_with_part(h)
    position_stop.is_open = False
    position_stop.is_closed = True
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
