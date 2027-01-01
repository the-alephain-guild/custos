"""Replacing a resting slot stop: place the new one, cancel the old once it is accepted.

The venue's answers are played by the in-memory harness, so each can come late, be a
refusal, come twice, or not come at all; orders start as submitted and are open only
once accepted. Whether a venue may be asked at all is the registered capability table.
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
from nautilus_trader.model import OrderSide, OrderType, Price

from tests.toolkit._protective_harness import (
    REGISTERED_RUN,
    accept,
    cancel_confirmed,
    cancel_refused,
    close,
    fill,
    fill_entry,
    reject,
    slot_harness,
    stops,
)
from tests.toolkit._strategy_harness import Harness

_SHOWN = VenueKey("binance_perpetual", True, False, RunEnvironment.BACKTEST, True)
_SECOND = 1_000_000_000


# ---- the capability table -------------------------------------------------------


def test_the_simulated_venue_with_reduce_only_enforced_is_registered() -> None:
    capabilities = capabilities_for(_SHOWN)
    assert capabilities is not None
    assert capabilities.place_then_cancel
    assert capabilities.oversize_stop_closes_to_position


def test_the_testnet_is_registered_and_live_is_not() -> None:
    testnet = capabilities_for(VenueKey("binance_perpetual", True, False, RunEnvironment.TESTNET))
    assert testnet is not None
    assert testnet.place_then_cancel
    assert testnet.oversize_stop_closes_to_position
    assert capabilities_for(VenueKey("binance_perpetual", True, False, RunEnvironment.LIVE)) is None


@pytest.mark.parametrize(
    "key",
    [
        VenueKey("binance_perpetual", True, False, RunEnvironment.BACKTEST, False),
        VenueKey("binance_perpetual", True, False, RunEnvironment.LIVE),
        VenueKey("binance_perpetual", True, True, RunEnvironment.TESTNET),
        VenueKey("binance_perpetual", False, False, RunEnvironment.TESTNET),
        VenueKey("okx_perpetual", True, False, RunEnvironment.TESTNET),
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


def _priced(orders: list[NS]) -> list[tuple[Decimal, Decimal]]:
    return [(o.quantity.as_decimal(), o.trigger_price.as_decimal()) for o in orders]


def _warnings(h: Harness) -> list[str]:
    return [str(call.args[0]) for call in h.log.warning.call_args_list]


def _markets(h: Harness) -> list[NS]:
    return [o for o in h.sent if o.order_type is OrderType.MARKET]


def _open_with_part(h: Harness) -> tuple[NS, NS]:
    """A long of 1 at 100 with a part of 0.5 bought at 110; both stops accepted."""
    fill_entry(h, "1")
    h.position.quantity = Decimal("1.5")
    fill_entry(h, "0.5", slot="addon", price="110")
    position_stop, part_stop = stops(h)
    accept(h, position_stop)
    accept(h, part_stop)
    return position_stop, part_stop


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
    accept(h, old)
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
    accept(h, new)
    assert h.cancelled == [old.client_order_id]
    assert slots.position.stop_price == Decimal("95.00")
    assert slots.replacement(POSITION_SLOT) is not None, "done once the old one is gone"

    cancel_confirmed(h, old)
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
    accept(h, merged)
    assert sorted(h.cancelled) == sorted([first.client_order_id, delta.client_order_id])


def test_a_part_stop_is_replaced_for_its_own_quantity() -> None:
    h = _registered({"addon": Decimal("104")})
    _position_stop, part_stop = _open_with_part(h)
    decision = h._protective_stops.protect(h.ctx, Decimal("104.5"), slot="addon")
    assert decision.action is StopAction.REPLACE
    new_part = stops(h)[-1]
    assert _priced([new_part]) == [(Decimal("0.500"), Decimal("104.50"))]
    accept(h, new_part)
    assert h.cancelled == [part_stop.client_order_id], "the position-wide stop is untouched"


def test_a_stated_loosening_is_a_replacement_held_to_the_bound() -> None:
    h = _registered()
    fill_entry(h, "1")
    decision = h._protective_stops.protect(h.ctx, Decimal("50"), loosen_reason="window over")
    assert decision.action is StopAction.REPLACE
    assert decision.loosened
    assert decision.price == Decimal("80.00")
    assert _priced(stops(h))[-1] == (Decimal("1.000"), Decimal("80.00"))


# ---- the venue says no, late, twice, or not at all -------------------------------------


def test_a_refused_new_stop_keeps_the_old_one_and_its_price() -> None:
    h = _registered()
    fill_entry(h, "1")
    (old,) = stops(h)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    reject(h, new, "-4016 limit price can't be higher than the cap")
    slots = h.ctx.protective_slots
    assert h.cancelled == []
    h.pause.assert_not_called()
    assert slots.position.stop_price == Decimal("90.00")
    assert slots.order_ids(POSITION_SLOT) == [old.client_order_id]
    assert slots.replacement(POSITION_SLOT) is None
    assert slots.repair_deadline(POSITION_SLOT) == 0, "an intact old stop needs no cooldown"

    again = h._protective_stops.protect(h.ctx, Decimal("95"))
    assert again.action is StopAction.REPLACE, "a later request may try again"


def test_a_refused_new_stop_lets_the_waiting_request_try() -> None:
    h = _registered()
    fill_entry(h, "1")
    h._protective_stops.protect(h.ctx, Decimal("95"))
    first = stops(h)[-1]
    assert h._protective_stops.protect(h.ctx, Decimal("96")).action is StopAction.QUEUED
    reject(h, first)
    assert _priced(stops(h))[-1] == (Decimal("1.000"), Decimal("96.00"))


def test_a_refusal_reported_twice_is_still_no_failed_close() -> None:
    h = _registered()
    fill_entry(h, "1")
    (old,) = stops(h)
    accept(h, old)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    reject(h, new)
    reject(h, new)
    assert h.cancelled == [], "no cancel-all on the repeat"
    assert h.ctx.order_tracker.close_reject_count == 0
    h.pause.assert_not_called()


def test_an_old_stop_whose_cancel_is_refused_is_asked_again_and_no_third_stop_goes_out() -> None:
    h = _registered()
    fill_entry(h, "1")
    (old,) = stops(h)
    accept(h, old)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    accept(h, new)
    assert h.cancelled == [old.client_order_id]

    cancel_refused(h, old)
    queued = h._protective_stops.protect(h.ctx, Decimal("97"))
    assert queued.action is StopAction.QUEUED
    h.clock.advance(1 * _SECOND)
    assert h.cancelled == [old.client_order_id], "not again before the back-off"
    h.clock.advance(5 * _SECOND)
    assert h.cancelled == [old.client_order_id, old.client_order_id]
    assert len(stops(h)) == 2, "no third stop while two rest"

    cancel_confirmed(h, old)
    assert _priced(stops(h))[-1] == (Decimal("1.000"), Decimal("97.00")), "the queued request"


def test_an_old_stop_whose_cancel_goes_unanswered_is_queried_not_cancelled_again() -> None:
    h = _registered()
    fill_entry(h, "1")
    (old,) = stops(h)
    accept(h, old)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    accept(h, stops(h)[-1])
    h.clock.advance(6 * _SECOND)
    assert h.cancelled == [old.client_order_id], "a second cancel would be ignored"
    assert h.queried == [old.client_order_id]
    assert len(stops(h)) == 2


def test_requests_during_a_replacement_keep_only_the_latest() -> None:
    h = _registered()
    fill_entry(h, "1")
    (old,) = stops(h)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    assert h._protective_stops.protect(h.ctx, Decimal("96")).action is StopAction.QUEUED
    assert h._protective_stops.protect(h.ctx, Decimal("97")).action is StopAction.QUEUED
    assert len(stops(h)) == 2
    new = stops(h)[-1]
    accept(h, new)
    cancel_confirmed(h, old)
    assert _priced(stops(h)[2:]) == [(Decimal("1.000"), Decimal("97.00"))]


def test_a_request_equal_to_the_stop_on_its_way_drops_what_was_queued() -> None:
    h = _registered()
    fill_entry(h, "1")
    (old,) = stops(h)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    h._protective_stops.protect(h.ctx, Decimal("97"))
    assert h._protective_stops.protect(h.ctx, Decimal("95")).action is StopAction.UNCHANGED
    accept(h, stops(h)[-1])
    cancel_confirmed(h, old)
    assert len(stops(h)) == 2


def test_a_new_stop_never_accepted_is_given_up_and_the_old_one_stays() -> None:
    h = _registered()
    fill_entry(h, "1")
    (old,) = stops(h)
    accept(h, old)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    h.position.quantity = Decimal("1.5")
    fill_entry(h, "0.5")
    h.clock.fire()
    assert len(stops(h)) == 2, "nothing more is placed while the replacement is on its way"
    h.clock.advance(31 * _SECOND)
    slots = h.ctx.protective_slots
    assert slots.replacement(POSITION_SLOT) is None
    assert h.cancelled == [new.client_order_id]
    assert slots.position.stop_price == Decimal("90.00")
    assert _priced(stops(h))[-1] == (Decimal("0.500"), Decimal("90.00")), "the add is covered"


def test_a_new_stop_that_ends_without_a_word_ends_the_replacement() -> None:
    h = _registered()
    fill_entry(h, "1")
    h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    close(new)  # expired, with no event the toolkit routes
    h._protective_stops.maintain(h.ctx)
    assert h.ctx.protective_slots.replacement(POSITION_SLOT) is None


def test_a_new_stop_cancelled_after_it_took_over_is_put_back_at_the_new_price_at_once() -> None:
    h = _registered()
    fill_entry(h, "1")
    (old,) = stops(h)
    accept(h, old)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    accept(h, new)
    cancel_confirmed(h, new)
    put_back = stops(h)[2:]
    assert _priced(put_back) == [(Decimal("1.000"), Decimal("95.00"))], (
        "the old stop is on its way out and covers nothing"
    )
    assert h.ctx.protective_slots.owner_of(put_back[0].client_order_id) == POSITION_SLOT


def test_a_new_stop_that_fills_before_its_acceptance_is_read_still_retires_the_old_one() -> None:
    h = _registered()
    fill_entry(h, "1")
    (old,) = stops(h)
    accept(h, old)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    fill(h, new, "0.4", position_left="0.6", price="95")
    assert h.cancelled == [old.client_order_id]
    assert h.ctx.protective_slots.position.stop_price == Decimal("95.00")


def test_a_part_fill_is_accounted_before_anything_is_covered_again() -> None:
    h = _registered({"addon": Decimal("104")})
    _position_stop, old_part = _open_with_part(h)
    h._protective_stops.protect(h.ctx, Decimal("104.5"), slot="addon")
    new_part = stops(h)[-1]
    cancel_confirmed(h, old_part)  # cancelled from outside before the new one is accepted
    fill(h, new_part, "0.2", position_left="1.3", price="104.5")
    assert h.ctx.protective_slots.slot("addon").quantity == Decimal("0.3")
    assert len(stops(h)) == 3, "the new stop's 0.3 left is the part's 0.3: nothing to add"


def test_an_old_part_stop_that_fills_mid_replacement_takes_the_new_one_with_it() -> None:
    h = _registered({"addon": Decimal("104")})
    _position_stop, old_part = _open_with_part(h)
    h._protective_stops.protect(h.ctx, Decimal("104.5"), slot="addon")
    new_part = stops(h)[-1]
    fill(h, old_part, "0.5", position_left="1", price="104")
    slots = h.ctx.protective_slots
    assert slots.parts == {}
    assert h.cancelled == [new_part.client_order_id], "a retired part keeps no stop"
    assert len(stops(h)) == 3


def test_both_stops_of_a_part_filling_is_counted_as_an_over_reduction() -> None:
    h = _registered({"addon": Decimal("104")})
    _position_stop, old_part = _open_with_part(h)
    h._protective_stops.protect(h.ctx, Decimal("104.5"), slot="addon")
    new_part = stops(h)[-1]
    fill(h, new_part, "0.5", position_left="1", price="104.5")
    fill(h, old_part, "0.5", position_left="0.5", price="104")
    slots = h.ctx.protective_slots
    assert slots.over_reductions == 1
    assert any("closed more than slot addon" in w for w in _warnings(h))
    assert slots.position.quantity == Decimal("0.5")


def test_a_part_opened_again_does_not_take_over_a_stop_of_the_part_before_it() -> None:
    h = _registered({"addon": Decimal("104")})
    _position_stop, old_part = _open_with_part(h)
    h._protective_stops.protect(h.ctx, Decimal("104.5"), slot="addon")
    in_flight = stops(h)[-1]
    fill(h, old_part, "0.5", position_left="1", price="104")
    cancel_refused(h, in_flight)
    # The part opens again higher up and is priced afresh.
    h.protective_stop_price = lambda _ctx, slot, _avg: {
        POSITION_SLOT: Decimal("90"),
        "addon": Decimal("150"),
    }[slot]
    h.position.quantity = Decimal("1.5")
    fill_entry(h, "0.5", slot="addon", price="160")
    slots = h.ctx.protective_slots
    fresh = stops(h)[-1]
    assert slots.owner_of(fresh.client_order_id) == "addon"
    assert _priced([fresh]) == [(Decimal("0.500"), Decimal("150.00"))]
    assert slots.owner_of(in_flight.client_order_id) is None
    assert slots.retired_from(in_flight.client_order_id) == "addon"


# ---- the position goes flat ----------------------------------------------------------


def test_a_stop_still_on_its_way_when_the_position_closes_is_cancelled_and_its_refusal_is_no_failed_close() -> (  # noqa: E501
    None
):
    h = _registered()
    fill_entry(h, "1")
    (old,) = stops(h)
    accept(h, old)
    h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    fill(h, old, "1", position_left="0")
    assert h._protective_stops.on_position_closed(h.ctx) == 1
    assert h.cancelled == [new.client_order_id], "submitted, not yet accepted: still cancelled"
    reject(h, new, "-2022 ReduceOnly Order is rejected")
    assert h.cancelled == [new.client_order_id], "its refusal is not a failed close"
    assert h.ctx.order_tracker.close_reject_count == 0


def test_a_close_refused_for_logic_cancels_other_orders_but_not_the_slot_stops() -> None:
    h = _registered()
    fill_entry(h, "1")
    (slot_stop,) = stops(h)
    accept(h, slot_stop)
    orphan = h.order(
        OrderType.LIMIT,
        quantity=h.instrument.make_qty(Decimal("1")),
        order_side=OrderSide.SELL,
        reduce_only=True,
    )
    orphan.is_open = True
    close_order = h.order(
        OrderType.MARKET,
        quantity=h.instrument.make_qty(Decimal("1")),
        order_side=OrderSide.SELL,
        reduce_only=True,
    )
    reject(h, close_order, "-2022 ReduceOnly Order is rejected")
    assert h.cancelled == [orphan.client_order_id]
    assert slot_stop.client_order_id not in h.cancelled


# ---- refusals that will not go away ----------------------------------------------------


def test_a_stop_refused_as_triggering_at_once_leaves_at_the_market() -> None:
    h = slot_harness()
    fill_entry(h, "1")
    (refused,) = stops(h)
    reject(h, refused, "-2021 Order would immediately trigger.")
    (market,) = _markets(h)
    assert market.quantity.as_decimal() == Decimal("1.000")
    assert market.is_reduce_only
    assert h.ctx.protective_slots.owner_of(market.client_order_id) == POSITION_SLOT


@pytest.mark.parametrize(("slot", "pauses"), [("addon", 1), (None, 0)])
def test_a_part_refused_again_and_again_pauses_new_risk(slot, pauses) -> None:
    """Without the position-wide stop only entries wait, and exits go on."""
    h = slot_harness({"addon": Decimal("95")})
    fill_entry(h, "1", slot=slot)
    for _ in range(3):
        refused = [s for s in stops(h) if (s.trigger_price == Decimal("95")) is (slot is not None)]
        reject(h, refused[-1], "-1111 precision is over the maximum defined for this asset")
        h.now_ns += 31 * _SECOND
        h._protective_stops.maintain(h.ctx)
    assert h.pause.call_count == pauses
    assert h._unprotected.any() is (slot is None)


def test_an_accepted_stop_resets_the_refusals_in_a_row() -> None:
    h = slot_harness()
    fill_entry(h, "1")
    for _ in range(2):
        reject(h, stops(h)[-1])
        h.now_ns += 31 * _SECOND
        h._protective_stops.maintain(h.ctx)
    accept(h, stops(h)[-1])
    assert h.ctx.protective_slots.refusals == {}


# ---- the bound follows each slot's own entries --------------------------------------


def test_an_add_that_moves_the_slot_past_its_stop_is_covered_at_the_bound() -> None:
    h = slot_harness()
    fill_entry(h, "1")
    h.position.quantity = Decimal("2")
    h.position.avg_px_open = Decimal("125")
    fill_entry(h, "1", price="150")
    h.clock.fire()
    first, delta = stops(h)
    assert first.trigger_price.as_decimal() == Decimal("90.00")
    assert _priced([delta]) == [(Decimal("1.000"), Decimal("100.00"))], "bound of 125 avg"
    assert any("looser than its bound" in w for w in _warnings(h))


def test_where_replacement_is_registered_the_slot_moves_to_its_new_bound() -> None:
    h = _registered()
    fill_entry(h, "1")
    (first,) = stops(h)
    accept(h, first)
    h.position.quantity = Decimal("2")
    h.position.avg_px_open = Decimal("125")
    fill_entry(h, "1", price="150")
    h.clock.fire()
    replacing = stops(h)[-1]
    assert _priced([replacing]) == [(Decimal("2.000"), Decimal("100.00"))]
    assert h.ctx.protective_slots.replacement(POSITION_SLOT) is not None


def test_an_add_made_for_a_part_does_not_move_the_position_wide_bound() -> None:
    h = slot_harness({"addon": Decimal("140")})
    fill_entry(h, "1")
    h.position.quantity = Decimal("2")
    h.position.avg_px_open = Decimal("125")
    fill_entry(h, "1", slot="addon", price="150")
    h.clock.fire()
    position_delta = stops(h)[-1]
    assert h.ctx.protective_slots.owner_of(position_delta.client_order_id) == POSITION_SLOT
    assert position_delta.trigger_price.as_decimal() == Decimal("90.00")
    assert not any("looser than its bound" in w for w in _warnings(h))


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
    fill(h, part_stop, "0.5", position_left="1", price="104")
    assert h.ctx.protective_slots.parts == {}


def test_a_shrink_where_an_oversize_stop_is_not_shown_to_stop_at_the_position_is_warned() -> None:
    h = slot_harness({"addon": Decimal("104")})
    _part_closed_by_its_stop(h)
    assert any("not shown to close only the position" in w for w in _warnings(h))


def test_a_shrink_where_an_oversize_stop_is_shown_to_stop_at_the_position_is_quiet() -> None:
    h = _registered({"addon": Decimal("104")})
    _part_closed_by_its_stop(h)
    assert not any("not shown to close only the position" in w for w in _warnings(h))


# ---- the price a stop is judged against ----------------------------------------------


def test_a_stop_below_a_fill_above_the_last_bar_rests() -> None:
    h = slot_harness({"addon": Decimal("104")})
    h.bars = [NS(close=Decimal("100"), ts_event=0)]
    fill_entry(h, "1", price="100")
    h.position.quantity = Decimal("1.5")
    fill_entry(h, "0.5", slot="addon", price="110")
    part_stop = stops(h)[-1]
    assert h.ctx.protective_slots.owner_of(part_stop.client_order_id) == "addon"
    assert _markets(h) == [], "104 is under the 110 just filled, not through the market"


# ---- after a restart -------------------------------------------------------------------


def test_a_restart_with_a_position_wires_fail_closed() -> None:
    h = slot_harness()
    h.cache.bar = lambda _bar_type: NS(close=Decimal("100"), ts_event=0)
    OrderReconciler(h).recover_from_existing_positions()
    h.pause.assert_called_once()
    # Nothing says what the position is, so it gets one stop, at a price of its own
    # average: a tick inside the 80 its bound would be.
    assert [(o.quantity.as_decimal(), o.trigger_price) for o in h.sent] == [
        (Decimal("1"), Price.from_str("80.01"))
    ]
    assert h._protective_stops.protect(h.ctx, Decimal("95")).action is StopAction.REFUSED


def test_an_entry_while_unreclaimed_places_no_slot_stop() -> None:
    h = slot_harness()
    h._protective_stops.mark_unreclaimed(h.ctx, "a test")
    fill_entry(h, "1")
    assert h.sent == []


# ---- wiring ----------------------------------------------------------------------------


def test_the_position_closed_event_takes_every_slot_stop_down() -> None:
    """Through the event handler, not the coordinator: the simulated venue cancels
    reduce-only stops of a flat position by itself, so the engine cannot show this."""
    from custos_toolkit_nautilus.adapter.coordinators import TradeEventHandler

    h = slot_harness({"addon": Decimal("104")})
    position_stop, part_stop = _open_with_part(h)
    h.positions = []
    TradeEventHandler(h).handle_position_closed(
        NS(
            instrument_id=h.instrument.id,
            ts_event=0,
            realized_pnl=NS(as_decimal=lambda: Decimal("0")),
        )
    )
    assert sorted(h.cancelled) == sorted([position_stop.client_order_id, part_stop.client_order_id])
    assert h.ctx.protective_slots.order_ids() == []
