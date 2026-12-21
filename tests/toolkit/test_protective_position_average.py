"""The toolkit's own record of what the position cost, kept in decimals.

The engine's open average is a float, and after a restart it is the venue's figure
rounded to the price precision; carrying on from either drifts. The toolkit counts the
position from its fills instead: each fill that grows it is weighted in at its exact
price, an exit leaves the average as it was, and a restart that knows the position
only from the venue knows its quantity but not its cost.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS

from custos_toolkit_nautilus.adapter.protective_slots import ProtectiveSlots
from nautilus_trader.model import ClientOrderId, OrderSide, Price

from tests.toolkit._protective_harness import REGISTERED_RUN, slot_harness
from tests.toolkit._strategy_harness import Harness


def test_fills_at_neighbouring_prices_average_exactly() -> None:
    slots = ProtectiveSlots()
    slots.track_fill(is_long=True, quantity_after=Decimal("1"), price=Decimal("100.1"))
    slots.track_fill(is_long=True, quantity_after=Decimal("3"), price=Decimal("100.2"))
    assert slots.held_quantity == Decimal("3")
    assert slots.held_average == (Decimal("100.1") + Decimal("100.2") * 2) / 3


def test_an_exit_leaves_the_average_as_it_was() -> None:
    slots = ProtectiveSlots()
    slots.track_fill(is_long=True, quantity_after=Decimal("1"), price=Decimal("100.1"))
    slots.track_fill(is_long=True, quantity_after=Decimal("3"), price=Decimal("100.2"))
    before = slots.held_average
    slots.track_fill(is_long=True, quantity_after=Decimal("2"), price=Decimal("150"))
    assert slots.held_quantity == Decimal("2")
    assert slots.held_average == before


def test_flat_forgets_the_cost_and_the_next_position_starts_from_its_own_fill() -> None:
    slots = ProtectiveSlots()
    slots.track_fill(is_long=True, quantity_after=Decimal("2"), price=Decimal("100"))
    slots.track_fill(is_long=None, quantity_after=Decimal("0"), price=Decimal("90"))
    assert slots.held_quantity == 0 and slots.held_long is None
    slots.track_fill(is_long=True, quantity_after=Decimal("1"), price=Decimal("80"))
    assert slots.held_average == Decimal("80")


def test_a_fill_through_zero_starts_the_new_side_at_its_price() -> None:
    slots = ProtectiveSlots()
    slots.track_fill(is_long=True, quantity_after=Decimal("2"), price=Decimal("100"))
    slots.track_fill(is_long=False, quantity_after=Decimal("1"), price=Decimal("99"))
    assert (slots.held_long, slots.held_quantity, slots.held_average) == (
        False,
        Decimal("1"),
        Decimal("99"),
    )


def test_a_cost_carried_from_a_checkpoint_is_weighted_on_exactly() -> None:
    carried = Decimal("100.1666666666666666666666667")
    slots = ProtectiveSlots()
    slots.restore_held(is_long=True, quantity=Decimal("3"), average=carried)
    slots.track_fill(is_long=True, quantity_after=Decimal("4"), price=Decimal("100.3"))
    assert slots.held_average == (carried * 3 + Decimal("100.3")) / 4


def test_an_unknown_cost_stays_unknown_until_flat() -> None:
    slots = ProtectiveSlots()
    slots.restore_held(is_long=True, quantity=Decimal("1"), average=None)
    slots.track_fill(is_long=True, quantity_after=Decimal("2"), price=Decimal("101"))
    assert slots.held_average is None and slots.held_quantity == Decimal("2")
    slots.clear()
    slots.track_fill(is_long=True, quantity_after=Decimal("1"), price=Decimal("90"))
    assert slots.held_average == Decimal("90")


def _fill(h: Harness, client_order_id: str, quantity: str, price: str, position: str) -> None:
    h.position.quantity = Decimal(position)
    if h.position.quantity <= 0:
        h.positions = []
    h._protective_stops.on_fill(
        h.ctx,
        NS(
            client_order_id=ClientOrderId(client_order_id),
            last_qty=Decimal(quantity),
            last_px=Price.from_str(price),
            order_side=OrderSide.SELL if client_order_id.startswith("X") else OrderSide.BUY,
            ts_event=h.now_ns,
        ),
    )


def test_every_fill_is_counted_at_its_own_price_and_never_at_the_engines_average() -> None:
    h = slot_harness()
    h.position.avg_px_open = 777.7  # the engine's float: never read for the cost
    _fill(h, "E-1", "1", "100.10", position="1")
    _fill(h, "E-2", "2", "100.20", position="3")
    _fill(h, "X-1", "1", "105.00", position="2")
    slots = h.ctx.protective_slots
    assert slots.held_quantity == Decimal("2")
    assert slots.held_average == (Decimal("100.10") + Decimal("100.20") * 2) / 3


def test_a_restart_known_only_from_the_venue_knows_the_quantity_not_the_cost() -> None:
    h = slot_harness(run=REGISTERED_RUN)
    h.position.avg_px_open = 100.165
    h._protective_stops.reclaim(h.ctx, h.position)
    slots = h.ctx.protective_slots
    assert (slots.held_long, slots.held_quantity, slots.held_average) == (
        True,
        Decimal("1"),
        None,
    )
