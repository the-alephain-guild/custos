"""Replacing a resting slot stop: place the new one, cancel the old once it is accepted.

The venue's answers are played by the in-memory harness, so each can come late, be a
refusal, or not come at all. Whether a venue may be asked at all is the registered
capability table.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS

import pytest
from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler
from custos_toolkit_nautilus.adapter.protective_replacement import (
    RunDeclaration,
    RunEnvironment,
    VenueKey,
    capabilities_for,
)
from custos_toolkit_nautilus.adapter.protective_slots import POSITION_SLOT, StopAction

from tests.toolkit._protective_harness import (
    REGISTERED_RUN,
    close,
    fill_entry,
    slot_harness,
    stops,
)
from tests.toolkit._strategy_harness import Harness

_SHOWN = VenueKey("binance_perpetual", True, False, RunEnvironment.BACKTEST, True)


# ---- the capability table -------------------------------------------------------


def test_the_simulated_venue_with_reduce_only_enforced_is_registered() -> None:
    capabilities = capabilities_for(_SHOWN)
    assert capabilities is not None
    assert capabilities.place_then_cancel
    assert capabilities.oversize_stop_closes_to_position


@pytest.mark.parametrize(
    "key",
    [
        VenueKey("binance_perpetual", True, False, RunEnvironment.BACKTEST, False),
        VenueKey("binance_perpetual", True, False, RunEnvironment.TESTNET),
        VenueKey("binance_perpetual", True, False, RunEnvironment.LIVE),
        VenueKey("binance_perpetual", True, False, RunEnvironment.SANDBOX),
        VenueKey("binance_perpetual", True, True, RunEnvironment.BACKTEST, True),
        VenueKey("binance_perpetual", False, False, RunEnvironment.BACKTEST, True),
        VenueKey("okx_perpetual", True, False, RunEnvironment.BACKTEST, True),
    ],
    ids=lambda key: key.describe(),
)
def test_nothing_else_is_registered(key: VenueKey) -> None:
    assert capabilities_for(key) is None


@pytest.mark.parametrize(
    ("environment", "use_reduce_only", "message"),
    [
        ("paper", None, "must be one of"),
        ("backtest", None, "enforces reduce-only"),
        ("live", True, "only a backtest"),
    ],
)
def test_a_run_declaration_must_be_complete(
    environment: str, use_reduce_only: bool | None, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        RunDeclaration.of(environment, use_reduce_only=use_reduce_only)


# ---- helpers -----------------------------------------------------------------------


def _registered(prices: dict[str, Decimal] | None = None) -> Harness:
    return slot_harness(prices, run=REGISTERED_RUN)


def _accept(h: Harness, order: NS) -> None:
    h._protective_stops.on_accepted(h.ctx, order.client_order_id)


def _cancelled(h: Harness, order: NS) -> None:
    close(order)
    h._protective_stops.on_canceled(h.ctx, order.client_order_id)


def _fill(h: Harness, order: NS, quantity: str, *, position_left: str) -> None:
    """``order`` fills ``quantity``; the venue then reports ``position_left``."""
    q = Decimal(quantity)
    order.leaves_qty = h.instrument.make_qty(order.leaves_qty.as_decimal() - q)
    if order.leaves_qty.as_decimal() <= 0:
        close(order)
    h.position.quantity = Decimal(position_left)
    h._protective_stops.on_fill(h.ctx, NS(client_order_id=order.client_order_id, last_qty=q))


def _priced(orders: list[NS]) -> list[tuple[Decimal, Decimal]]:
    return [(o.quantity.as_decimal(), o.trigger_price.as_decimal()) for o in orders]


def _warnings(h: Harness) -> list[str]:
    return [str(call.args[0]) for call in h.log.warning.call_args_list]


# ---- where nothing is registered ---------------------------------------------------


def test_without_a_declared_run_a_tighter_stop_is_refused_and_the_old_one_stays() -> None:
    h = slot_harness()
    fill_entry(h, "1")
    decision = h._protective_stops.protect(h.ctx, Decimal("95"))
    assert decision.action is StopAction.REFUSED
    assert "not available" in decision.reason
    assert "run=undeclared" in decision.reason
    assert _priced(stops(h)) == [(Decimal("1.000"), Decimal("90.00"))]
    assert h.cancelled == []


def test_an_undeclared_run_also_refuses_a_stated_loosening() -> None:
    h = slot_harness()
    fill_entry(h, "1")
    decision = h._protective_stops.protect(h.ctx, Decimal("85"), loosen_reason="window over")
    assert decision.action is StopAction.REFUSED
    assert len(stops(h)) == 1


# ---- place, then cancel --------------------------------------------------------------


def test_a_tighter_stop_is_placed_before_the_old_one_is_cancelled() -> None:
    h = _registered()
    fill_entry(h, "1")
    (old,) = stops(h)
    decision = h._protective_stops.protect(h.ctx, Decimal("95"))
    assert decision.action is StopAction.REPLACE
    assert decision.price == Decimal("95.00")
    old_and_new = stops(h)
    assert _priced(old_and_new) == [
        (Decimal("1.000"), Decimal("90.00")),
        (Decimal("1.000"), Decimal("95.00")),
    ]
    assert h.cancelled == [], "nothing is cancelled before the new stop is accepted"
    slots = h.ctx.protective_slots
    assert slots.position.stop_price == Decimal("90.00"), "the price moves on acceptance"

    new = old_and_new[1]
    _accept(h, new)
    assert h.cancelled == [old.client_order_id]
    assert slots.position.stop_price == Decimal("95.00")
    assert slots.replacement(POSITION_SLOT) is not None, "done once the old one is gone"

    _cancelled(h, old)
    assert slots.replacement(POSITION_SLOT) is None
    assert slots.order_ids(POSITION_SLOT) == [new.client_order_id]


def test_tightening_merges_the_position_stops_into_one() -> None:
    h = _registered()
    fill_entry(h, "1")
    h.position.quantity = Decimal("1.5")
    fill_entry(h, "0.5")
    h.clock.fire()
    first, delta = stops(h)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    merged = stops(h)[-1]
    assert _priced([merged]) == [(Decimal("1.500"), Decimal("95.00"))]
    _accept(h, merged)
    assert sorted(h.cancelled) == sorted([first.client_order_id, delta.client_order_id])


def test_a_part_stop_is_replaced_for_its_own_quantity() -> None:
    h = _registered({"addon": Decimal("104")})
    fill_entry(h, "1")
    h.position.quantity = Decimal("1.5")
    fill_entry(h, "0.5", slot="addon", price="110")
    position_stop, part_stop = stops(h)
    decision = h._protective_stops.protect(h.ctx, Decimal("104.5"), slot="addon")
    assert decision.action is StopAction.REPLACE
    new_part = stops(h)[-1]
    assert _priced([new_part]) == [(Decimal("0.500"), Decimal("104.50"))]
    _accept(h, new_part)
    assert h.cancelled == [part_stop.client_order_id], "the position-wide stop is untouched"


def test_a_stated_loosening_is_a_replacement_held_to_the_bound() -> None:
    h = _registered()
    fill_entry(h, "1")
    decision = h._protective_stops.protect(h.ctx, Decimal("50"), loosen_reason="window over")
    assert decision.action is StopAction.REPLACE
    assert decision.loosened
    assert decision.price == Decimal("80.00")
    assert _priced(stops(h))[-1] == (Decimal("1.000"), Decimal("80.00"))


# ---- the venue says no, late, or not at all ------------------------------------------


def test_a_refused_new_stop_keeps_the_old_one_and_its_price() -> None:
    h = _registered()
    fill_entry(h, "1")
    (old,) = stops(h)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    close(new)
    OrderReconciler(h).handle_order_rejected(
        NS(
            instrument_id=h.instrument.id,
            client_order_id=new.client_order_id,
            reason="-2021 order would immediately trigger",
        )
    )
    slots = h.ctx.protective_slots
    assert h.cancelled == []
    h.pause.assert_not_called()
    assert slots.position.stop_price == Decimal("90.00")
    assert slots.order_ids(POSITION_SLOT) == [old.client_order_id]
    assert slots.replacement(POSITION_SLOT) is None
    assert slots.repair_deadline_ns == 0, "an intact old stop needs no repair cooldown"

    again = h._protective_stops.protect(h.ctx, Decimal("95"))
    assert again.action is StopAction.REPLACE, "a later request may try again"


def test_an_old_stop_that_will_not_cancel_is_retried_and_no_third_stop_goes_out() -> None:
    h = _registered()
    fill_entry(h, "1")
    (old,) = stops(h)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    _accept(h, new)
    assert h.cancelled == [old.client_order_id]

    OrderReconciler(h).handle_order_cancel_rejected(
        NS(instrument_id=h.instrument.id, client_order_id=old.client_order_id, reason="busy")
    )
    queued = h._protective_stops.protect(h.ctx, Decimal("97"))
    assert queued.action is StopAction.QUEUED
    h.now_ns += 1_000_000_000
    h._protective_stops.maintain(h.ctx)
    assert h.cancelled == [old.client_order_id], "not again before the back-off"
    h.now_ns += 10_000_000_000
    h._protective_stops.maintain(h.ctx)
    assert h.cancelled == [old.client_order_id, old.client_order_id]
    assert len(stops(h)) == 2, "no third stop while two rest"

    _cancelled(h, old)
    assert _priced(stops(h))[-1] == (Decimal("1.000"), Decimal("97.00")), "the queued request"


def test_requests_during_a_replacement_keep_only_the_latest() -> None:
    h = _registered()
    fill_entry(h, "1")
    (old,) = stops(h)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    assert h._protective_stops.protect(h.ctx, Decimal("96")).action is StopAction.QUEUED
    assert h._protective_stops.protect(h.ctx, Decimal("97")).action is StopAction.QUEUED
    assert len(stops(h)) == 2
    new = stops(h)[-1]
    _accept(h, new)
    _cancelled(h, old)
    assert _priced(stops(h)[2:]) == [(Decimal("1.000"), Decimal("97.00"))]


def test_a_request_equal_to_the_stop_on_its_way_drops_what_was_queued() -> None:
    h = _registered()
    fill_entry(h, "1")
    (old,) = stops(h)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    h._protective_stops.protect(h.ctx, Decimal("97"))
    assert h._protective_stops.protect(h.ctx, Decimal("95")).action is StopAction.UNCHANGED
    _accept(h, stops(h)[-1])
    _cancelled(h, old)
    assert len(stops(h)) == 2


def test_a_new_stop_that_fills_before_its_acceptance_is_read_still_retires_the_old_one() -> None:
    h = _registered()
    fill_entry(h, "1")
    (old,) = stops(h)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    _fill(h, new, "0.4", position_left="0.6")
    assert h.cancelled == [old.client_order_id]
    assert h.ctx.protective_slots.position.stop_price == Decimal("95.00")


def test_an_old_part_stop_that_fills_mid_replacement_takes_the_new_one_with_it() -> None:
    h = _registered({"addon": Decimal("104")})
    fill_entry(h, "1")
    h.position.quantity = Decimal("1.5")
    fill_entry(h, "0.5", slot="addon", price="110")
    _position_stop, old_part = stops(h)
    h._protective_stops.protect(h.ctx, Decimal("104.5"), slot="addon")
    new_part = stops(h)[-1]
    _fill(h, old_part, "0.5", position_left="1")
    slots = h.ctx.protective_slots
    assert slots.parts == {}
    assert h.cancelled == [new_part.client_order_id], "a retired part keeps no stop"
    assert len(stops(h)) == 3


def test_both_stops_of_a_part_filling_is_counted_as_an_over_reduction() -> None:
    h = _registered({"addon": Decimal("104")})
    fill_entry(h, "1")
    h.position.quantity = Decimal("1.5")
    fill_entry(h, "0.5", slot="addon", price="110")
    _position_stop, old_part = stops(h)
    h._protective_stops.protect(h.ctx, Decimal("104.5"), slot="addon")
    new_part = stops(h)[-1]
    _fill(h, new_part, "0.5", position_left="1")
    _fill(h, old_part, "0.5", position_left="0.5")
    slots = h.ctx.protective_slots
    assert slots.over_reductions == 1
    assert any("closed more than slot addon" in w for w in _warnings(h))
    assert slots.position.quantity == Decimal("0.5")


# ---- a smaller position under a larger stop ------------------------------------------


def _part_closed_by_its_stop(h: Harness) -> None:
    """A venue that resized the position-wide stop to 1.5; the part's stop then fills."""
    fill_entry(h, "1")
    h.position.quantity = Decimal("1.5")
    fill_entry(h, "0.5", slot="addon", price="110")
    position_stop, part_stop = stops(h)
    position_stop.leaves_qty = h.instrument.make_qty(Decimal("1.5"))
    h.clock.fire()
    assert stops(h) == [position_stop, part_stop], "resized, so no delta stop"
    assert h.ctx.protective_slots.owner_of(part_stop.client_order_id) == "addon"
    _fill(h, part_stop, "0.5", position_left="1")
    assert h.ctx.protective_slots.parts == {}


def test_a_shrink_where_an_oversize_stop_is_not_shown_to_stop_at_the_position_is_warned() -> None:
    h = slot_harness({"addon": Decimal("104")})
    _part_closed_by_its_stop(h)
    assert any("not shown to close only the position" in w for w in _warnings(h))


def test_a_shrink_where_an_oversize_stop_is_shown_to_stop_at_the_position_is_quiet() -> None:
    h = _registered({"addon": Decimal("104")})
    _part_closed_by_its_stop(h)
    assert not any("not shown to close only the position" in w for w in _warnings(h))
