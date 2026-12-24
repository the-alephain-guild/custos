"""Price rules and bookkeeping of strategy-priced protective slots."""

from __future__ import annotations

from decimal import Decimal

import pytest
from custos_toolkit_nautilus.adapter.protective_slots import (
    POSITION_SLOT,
    ProtectiveSlots,
    StopAction,
    decide_stop,
    outer_bound,
    validate_slot_name,
)

TICK = Decimal("0.1")
MAX_LOSS = Decimal("0.1")


def _long(current: Decimal | None, requested: str, **kwargs: object) -> object:
    return decide_stop(
        current=current,
        requested=Decimal(requested),
        average_entry=Decimal("100"),
        max_loss_pct=MAX_LOSS,
        tick_size=TICK,
        is_long=True,
        **kwargs,  # type: ignore[arg-type]
    )


def test_a_first_request_places_the_aligned_price() -> None:
    decision = _long(None, "95.07")
    assert decision.action is StopAction.PLACE
    assert decision.price == Decimal("95.0")
    assert not decision.held_to_bound


def test_a_tighter_request_replaces_and_an_equal_one_changes_nothing() -> None:
    assert _long(Decimal("95.0"), "96.0").action is StopAction.REPLACE
    unchanged = _long(Decimal("95.0"), "95.04")
    assert unchanged.action is StopAction.UNCHANGED
    assert unchanged.price == Decimal("95.0")


def test_a_looser_request_without_a_reason_is_refused_and_keeps_the_stop() -> None:
    decision = _long(Decimal("95.0"), "94.0")
    assert decision.action is StopAction.REFUSED
    assert decision.price == Decimal("95.0")
    assert "looser" in decision.reason


def test_a_stated_loosening_is_allowed_but_never_past_the_bound() -> None:
    loosened = _long(Decimal("95.0"), "93.0", loosen_reason="watch ended")
    assert loosened.action is StopAction.REPLACE
    assert loosened.loosened
    assert loosened.price == Decimal("93.0")

    held = _long(Decimal("95.0"), "80.0", loosen_reason="watch ended")
    assert held.action is StopAction.REPLACE
    assert held.price == Decimal("90.0")
    assert held.held_to_bound


def test_a_blank_loosening_reason_is_refused() -> None:
    assert _long(Decimal("95.0"), "93.0", loosen_reason="  ").action is StopAction.REFUSED


def test_a_first_request_looser_than_the_bound_is_placed_at_the_bound() -> None:
    decision = _long(None, "70")
    assert decision.action is StopAction.PLACE
    assert decision.price == Decimal("90.0")
    assert decision.held_to_bound


def test_the_bound_rounds_towards_the_tighter_side() -> None:
    # 100.03 x 0.9 = 90.027. Rounding down would put the bound at 90.0, looser than
    # the true bound; rounding up gives 90.1, which this input tells apart.
    assert outer_bound(Decimal("100.03"), MAX_LOSS, TICK, is_long=True) == Decimal("90.1")
    # 100.03 x 1.1 = 110.033; for a short the tighter side is down, 110.0.
    assert outer_bound(Decimal("100.03"), MAX_LOSS, TICK, is_long=False) == Decimal("110.0")


def test_alignment_cannot_carry_a_stop_past_the_bound() -> None:
    # 90.05 is inside the bound of 90.027 but a sell stop aligns down to 90.0, which
    # is past it; the stop has to land on the bound instead.
    decision = decide_stop(
        current=None,
        requested=Decimal("90.05"),
        average_entry=Decimal("100.03"),
        max_loss_pct=MAX_LOSS,
        tick_size=TICK,
        is_long=True,
    )
    assert decision.price == Decimal("90.1")
    assert decision.held_to_bound


def test_a_short_tightens_downwards() -> None:
    def short(current: Decimal | None, requested: str) -> object:
        return decide_stop(
            current=current,
            requested=Decimal(requested),
            average_entry=Decimal("100"),
            max_loss_pct=MAX_LOSS,
            tick_size=TICK,
            is_long=False,
        )

    assert short(Decimal("105.0"), "104.0").action is StopAction.REPLACE
    assert short(Decimal("105.0"), "106.0").action is StopAction.REFUSED
    held = short(None, "130")
    assert held.price == Decimal("110.0")
    assert held.held_to_bound


def test_a_non_positive_price_is_refused() -> None:
    assert _long(None, "0").action is StopAction.REFUSED


def test_a_part_slot_only_grows_with_its_own_fills() -> None:
    slots = ProtectiveSlots()
    slots.record_part_fill("addon", Decimal("0.1"), Decimal("110"))
    slots.record_part_fill("addon", Decimal("0.1"), Decimal("120"))
    addon = slots.slot("addon")
    assert addon is not None
    assert addon.quantity == Decimal("0.2")
    assert addon.average_entry == Decimal("115")
    with pytest.raises(ValueError):
        slots.record_part_fill("addon", Decimal("0"), Decimal("120"))


def test_a_part_exit_shrinks_the_slot_and_retires_it_at_zero() -> None:
    slots = ProtectiveSlots()
    slots.record_part_fill("addon", Decimal("0.2"), Decimal("115"))
    remaining = slots.record_part_exit("addon", Decimal("0.05"))
    assert remaining is not None
    assert remaining.quantity == Decimal("0.15")
    assert remaining.average_entry == Decimal("115")
    assert slots.record_part_exit("addon", Decimal("0.15")) is None
    assert slots.slot("addon") is None


def test_the_position_slot_covers_the_position_but_is_bounded_by_its_own_entries() -> None:
    slots = ProtectiveSlots()
    slots.record_position_fill(Decimal("1"), Decimal("100"))
    slots.record_part_fill("addon", Decimal("1"), Decimal("120"))
    slots.fit_to_position(Decimal("2"), Decimal("110"))
    assert slots.position.name == POSITION_SLOT
    assert slots.position.quantity == Decimal("2"), "its stops cover the whole position"
    assert slots.position.average_entry == Decimal("100"), "the part's add does not move it"


def test_the_position_slot_averages_its_own_adds() -> None:
    slots = ProtectiveSlots()
    slots.record_position_fill(Decimal("1"), Decimal("100"))
    slots.record_position_fill(Decimal("1"), Decimal("200"))
    slots.fit_to_position(Decimal("2"), Decimal("150"))
    assert slots.position.average_entry == Decimal("150")


def test_a_position_slot_without_entries_of_its_own_is_bounded_by_the_position() -> None:
    slots = ProtectiveSlots()
    slots.record_part_fill("addon", Decimal("1"), Decimal("120"))
    slots.fit_to_position(Decimal("1"), Decimal("120"))
    assert slots.position.entry_quantity == 0
    assert slots.position.average_entry == Decimal("120")


def test_the_position_slot_gives_up_entries_the_position_no_longer_holds() -> None:
    slots = ProtectiveSlots()
    slots.record_position_fill(Decimal("1"), Decimal("100"))
    slots.record_part_fill("addon", Decimal("0.5"), Decimal("120"))
    slots.fit_to_position(Decimal("1.5"), Decimal("106.67"))
    slots.fit_to_position(Decimal("1.1"), Decimal("106.67"))
    assert slots.position.entry_quantity == Decimal("0.6")
    assert slots.position.average_entry == Decimal("100"), "an exit leaves the average"


def test_parts_that_claim_more_than_the_position_give_up_the_latest_first() -> None:
    slots = ProtectiveSlots()
    slots.record_part_fill("a", Decimal("0.2"), Decimal("110"))
    slots.record_part_fill("b", Decimal("0.3"), Decimal("120"))
    assert slots.cap_parts_to(Decimal("0.4")) == ["b"]
    b = slots.slot("b")
    assert b is not None
    assert b.quantity == Decimal("0.2")
    assert slots.cap_parts_to(Decimal("0.4")) == []


def test_clearing_retires_every_slot() -> None:
    slots = ProtectiveSlots()
    slots.record_position_fill(Decimal("1"), Decimal("100"))
    slots.record_part_fill("addon", Decimal("0.2"), Decimal("115"))
    slots.fit_to_position(Decimal("1.2"), Decimal("102.5"))
    slots.clear()
    assert slots.position.quantity == 0
    assert slots.parts == {}


@pytest.mark.parametrize("name", ["", "position", "Addon", "add-on", "toolongname", "é"])
def test_slot_names_that_cannot_travel_in_an_order_id_are_refused(name: str) -> None:
    with pytest.raises(ValueError):
        validate_slot_name(name)


def test_a_short_lowercase_name_is_accepted() -> None:
    assert validate_slot_name("addon2") == "addon2"
