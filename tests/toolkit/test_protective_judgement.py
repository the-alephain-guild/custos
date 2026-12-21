"""What a restart concludes from the checkpoint and the venue, and what a quarantined
position still lacks, as a table: one row differs from "everything as recorded" in one
thing only, and names the finding it must come to."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest
from custos_toolkit_nautilus.adapter.protective_checkpoint import (
    OrderRecord,
    PositionRecord,
    SectionRecord,
    SlotRecord,
)
from custos_toolkit_nautilus.adapter.protective_judgement import (
    Coverage,
    FillEffect,
    Finding,
    HeldPosition,
    Outcome,
    PriceSource,
    RestingOrder,
    continue_numbering,
    coverage,
    fill_effect,
    guard_for,
    judge,
    judge_without_checkpoint,
    own_slot_orders,
    recorded_stop,
    same_average,
)
from custos_toolkit_nautilus.adapter.protective_order_ids import (
    SEQUENCE_LIMIT,
    SlotOrderId,
    owner_token,
)

D = Decimal
_OWNER = owner_token("Harness-000")
_KEY = "BTC-USDT.OKX"


def _id(sequence: int, slot: str = "position", cycle: int = 7, owner: str = _OWNER) -> str:
    return SlotOrderId(owner, cycle, sequence, slot).encode()


def _record(order_id: str, **changes: object) -> OrderRecord:
    record = OrderRecord(
        order_id=order_id,
        slot="position",
        side="SELL",
        order_type="STOP_MARKET",
        trigger_price=D("90.00"),
        quantity=D("2"),
        leaves=D("2"),
    )
    return replace(record, **changes)


def _resting(order_id: str, **changes: object) -> RestingOrder:
    order = RestingOrder(
        order_id=order_id,
        side="SELL",
        order_type="STOP_MARKET",
        trigger_price=D("90.0"),
        quantity=D("2.000"),
        leaves=D("2.000"),
        reduces=True,
    )
    return replace(order, **changes)


_MAIN, _PART, _OTHER = _id(0), _id(1, "addon"), _id(2)
_SECTION = SectionRecord(
    instrument_id=_KEY,
    state="open",
    position=PositionRecord("LONG", D("2"), D("100.004"), D("0.01")),
    cycle=7,
    next_sequence=3,
    last_cycle=7,
    orders=(_record(_MAIN),),
)
_HELD = HeldPosition(is_long=True, quantity=D("2.000"), average=D("100.00"))
_ORDERS = (_resting(_MAIN),)
_FLAT = replace(_SECTION, state="flat", position=None, orders=())
_HELD_BACK = replace(_SECTION, state="quarantined", quarantine_reason="r", quarantined_at="t")


# ---- one difference at a time ----------------------------------------------------------


def test_everything_as_recorded_is_restored() -> None:
    assert judge(_SECTION, _HELD, _ORDERS, confirmed=False).outcome is Outcome.RESTORE


_DIFFERENCES = [
    ("no record of it", None, _HELD, _ORDERS, Finding.NO_RECORD),
    ("no record, a stop left", None, None, _ORDERS, Finding.NO_RECORD),
    ("quarantined already", _HELD_BACK, _HELD, _ORDERS, Finding.STILL_QUARANTINED),
    ("gone, unconfirmed", _SECTION, None, (), Finding.FLAT_UNCONFIRMED),
    ("flat before, a stop rests", _FLAT, None, _ORDERS, Finding.FLAT_UNCONFIRMED),
    (
        "flat before, a stop written ahead",
        replace(_FLAT, intents=(_record(_MAIN),)),
        None,
        (),
        Finding.FLAT_UNCONFIRMED,
    ),
    (
        "another protective order",
        _SECTION,
        _HELD,
        (*_ORDERS, _resting("manual-1")),
        Finding.STRANGER,
    ),
    (
        "an own stop never recorded",
        _SECTION,
        _HELD,
        (*_ORDERS, _resting(_OTHER)),
        Finding.STRANGER,
    ),
    ("side", _SECTION, _HELD, (_resting(_MAIN, side="BUY"),), Finding.SIDE_CHANGED),
    ("type", _SECTION, _HELD, (_resting(_MAIN, order_type="MARKET"),), Finding.TYPE_CHANGED),
    (
        "trigger price",
        _SECTION,
        _HELD,
        (_resting(_MAIN, trigger_price=D("90.01")),),
        Finding.TRIGGER_CHANGED,
    ),
    (
        "quantity",
        _SECTION,
        _HELD,
        (_resting(_MAIN, quantity=D("3")),),
        Finding.QUANTITY_CHANGED,
    ),
    (
        "more left",
        replace(_SECTION, orders=(_record(_MAIN, leaves=D("1")),)),
        _HELD,
        _ORDERS,
        Finding.LEAVES_GREW,
    ),
    ("less left", _SECTION, _HELD, (_resting(_MAIN, leaves=D("1.5")),), Finding.LEAVES_SHRANK),
    (
        "a live order gone",
        replace(_SECTION, orders=(_record(_MAIN), _record(_OTHER))),
        _HELD,
        _ORDERS,
        Finding.ORDER_GONE,
    ),
    (
        "a superseded order gone",
        replace(_SECTION, orders=(_record(_MAIN), _record(_OTHER, state="superseded"))),
        _HELD,
        _ORDERS,
        Finding.ORDER_GONE,
    ),
    (
        "a retired order gone",
        replace(_SECTION, orders=(_record(_MAIN), _record(_OTHER, state="retired"))),
        _HELD,
        _ORDERS,
        Finding.ORDER_GONE,
    ),
    (
        "a guard gone",
        replace(_SECTION, guards=(_record(_OTHER),)),
        _HELD,
        _ORDERS,
        Finding.ORDER_GONE,
    ),
    (
        "an order written ahead gone",
        replace(_SECTION, intents=(_record(_OTHER),)),
        _HELD,
        _ORDERS,
        Finding.INTENT_GONE,
    ),
    ("opened", _FLAT, _HELD, (), Finding.OPENED),
    (
        "the other side",
        replace(_SECTION, orders=()),
        replace(_HELD, is_long=False),
        (),
        Finding.TURNED,
    ),
    ("larger", _SECTION, replace(_HELD, quantity=D("2.5")), _ORDERS, Finding.POSITION_QUANTITY),
    ("smaller", _SECTION, replace(_HELD, quantity=D("1.5")), _ORDERS, Finding.POSITION_QUANTITY),
    (
        "average",
        _SECTION,
        replace(_HELD, average=D("100.01")),
        _ORDERS,
        Finding.POSITION_AVERAGE,
    ),
    (
        "no average recorded",
        replace(_SECTION, position=PositionRecord("LONG", D("2"), None, D("0.01"))),
        _HELD,
        _ORDERS,
        Finding.POSITION_AVERAGE,
    ),
]


@pytest.mark.parametrize(
    ("section", "held", "orders", "finding"),
    [row[1:] for row in _DIFFERENCES],
    ids=[row[0] for row in _DIFFERENCES],
)
def test_one_difference_fails_closed_for_its_own_reason(section, held, orders, finding) -> None:
    judged = judge(section, held, orders, confirmed=False)
    assert (judged.outcome, judged.finding) == (Outcome.QUARANTINE, finding)
    assert judged.reason.startswith(finding.value)


@pytest.mark.parametrize(("held", "orders"), [(_HELD, ()), (None, _ORDERS), (_HELD, _ORDERS)])
def test_an_unreadable_checkpoint_fails_closed_whatever_is_there(held, orders) -> None:
    judged = judge(None, held, orders, confirmed=True, readable=False)
    assert (judged.outcome, judged.finding) == (Outcome.QUARANTINE, Finding.UNREADABLE)


@pytest.mark.parametrize("readable", [True, False])
def test_with_no_record_and_nothing_there_it_is_flat(readable) -> None:
    assert judge(None, None, (), confirmed=False, readable=readable).outcome is Outcome.FLAT


# ---- the order the findings are named in --------------------------------------------------


def test_the_first_difference_is_the_one_named() -> None:
    """Each row takes away the difference named before it."""
    recorded = replace(
        _SECTION, orders=(_record(_MAIN), _record(_PART)), intents=(_record(_OTHER),)
    )
    held = HeldPosition(is_long=True, quantity=D("5"), average=D("50"))
    short, moved = _resting(_MAIN, leaves=D("1")), _resting(_MAIN, trigger_price=D("80"))
    whole = _resting(_PART)
    cases = [
        ((moved, _resting("manual-1")), Finding.STRANGER),
        ((moved,), Finding.TRIGGER_CHANGED),
        ((short,), Finding.ORDER_GONE),
        ((short, whole), Finding.LEAVES_SHRANK),
        ((_resting(_MAIN), whole), Finding.INTENT_GONE),
        ((_resting(_MAIN), whole, _resting(_OTHER)), Finding.POSITION_QUANTITY),
    ]
    for orders, finding in cases:
        assert judge(recorded, held, orders, confirmed=True).finding is finding


# ---- a position that is gone ---------------------------------------------------------------


@pytest.mark.parametrize("confirmed", [True, False])
@pytest.mark.parametrize("orders", [(), (_record(_MAIN, state="retired"),)])
def test_flat_before_and_now_with_nothing_resting_needs_no_confirmation(orders, confirmed) -> None:
    """A stop of an earlier position that was being cancelled may have gone meanwhile."""
    entry = _resting("entry-1", side="BUY", reduces=False)
    judged = judge(replace(_FLAT, orders=orders), None, (entry,), confirmed=confirmed)
    assert (judged.outcome, judged.finding) == (Outcome.FLAT, None)


@pytest.mark.parametrize("section", [_FLAT, replace(_FLAT, intents=(_record(_MAIN),))])
def test_flat_before_with_a_stop_left_or_written_ahead_is_closed_once_confirmed(
    section,
) -> None:
    orders = () if section.intents else _ORDERS
    assert judge(section, None, orders, confirmed=True).outcome is Outcome.CLOSED


@pytest.mark.parametrize("orders", [(), _ORDERS])
def test_a_position_confirmed_gone_is_closed(orders) -> None:
    assert judge(_SECTION, None, orders, confirmed=True).outcome is Outcome.CLOSED


def test_a_quarantine_is_released_only_when_confirmed_flat_with_nothing_resting() -> None:
    assert judge(_HELD_BACK, None, (), confirmed=True).outcome is Outcome.RELEASE
    for held, orders, confirmed in [
        (None, (), False),
        (None, _ORDERS, True),
        (None, (_resting("manual-1", side="BUY"),), True),
        (_HELD, (), True),
    ]:
        judged = judge(_HELD_BACK, held, orders, confirmed=confirmed)
        assert judged.finding is Finding.STILL_QUARANTINED


def test_an_order_that_does_not_reduce_the_position_is_nobodys_stop() -> None:
    entry = _resting("entry-1", reduces=False)
    other_side = _resting("manual-2", side="BUY")
    judged = judge(_SECTION, _HELD, (*_ORDERS, entry, other_side), confirmed=False)
    assert judged.outcome is Outcome.RESTORE


# ---- the average -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("recorded", "reported", "tick", "same"),
    [
        ("100.005", "100.00", "0.01", True),
        ("100.0050000001", "100.00", "0.01", True),
        ("100.00501", "100.00", "0.01", False),
        ("100.005", "100.01", "0.01", True),
        ("100000000.005", "100000000.00", "0.01", True),
        # The margin follows the tick, not the price: a hundredth of a tick is over it.
        ("100000000.0051", "100000000.00", "0.01", False),
    ],
)
def test_averages_are_the_same_up_to_half_a_tick(recorded, reported, tick, same) -> None:
    assert same_average(D(recorded), D(reported), D(tick)) is same


# ---- a run without a directory --------------------------------------------------------------


@pytest.mark.parametrize(
    ("held", "orders", "outcome"),
    [
        (None, (), Outcome.FLAT),
        (None, (_resting("manual-1"),), Outcome.FLAT),
        (None, _ORDERS, Outcome.QUARANTINE),
        (_HELD, (), Outcome.QUARANTINE),
    ],
)
def test_without_a_checkpoint_a_position_or_an_own_stop_fails_closed(held, orders, outcome) -> None:
    judged = judge_without_checkpoint(held, orders, owner=_OWNER)
    assert judged.outcome is outcome
    assert judged.finding is (Finding.NO_CHECKPOINT if outcome is Outcome.QUARANTINE else None)


# ---- what is covered --------------------------------------------------------------------------


def test_what_counts_as_cover() -> None:
    assert coverage(_ORDERS, _SECTION, _HELD) == Coverage(D("2"), D("90.0"))


_NO_COVER = [
    ("a part's stop", _record(_MAIN, slot="addon"), _resting(_MAIN)),
    ("superseded", _record(_MAIN, state="superseded"), _resting(_MAIN)),
    ("retired", _record(_MAIN, state="retired"), _resting(_MAIN)),
    ("a cancel asked", _record(_MAIN, cancel_requested=True), _resting(_MAIN)),
    ("a cancel under way", _record(_MAIN), _resting(_MAIN, cancel_pending=True)),
    ("the other side", _record(_MAIN), _resting(_MAIN, side="BUY")),
    ("not only reducing", _record(_MAIN), _resting(_MAIN, reduces=False)),
    ("not recorded", _record(_OTHER), _resting(_MAIN)),
    ("no stop any more", _record(_MAIN), _resting(_MAIN, order_type="LIMIT")),
]


@pytest.mark.parametrize("where", ["orders", "intents"])
@pytest.mark.parametrize(
    ("record", "order"), [row[1:] for row in _NO_COVER], ids=[row[0] for row in _NO_COVER]
)
def test_what_does_not_count_as_cover(record, order, where) -> None:
    section = replace(_SECTION, **{"orders": (), where: (record,)})
    assert coverage((order,), section, _HELD) == Coverage(D("0"), None)


def test_an_order_known_elsewhere_to_be_going_does_not_count() -> None:
    assert coverage(_ORDERS, _SECTION, _HELD, leaving={_MAIN}).quantity == 0


def test_a_position_wide_stop_written_ahead_and_resting_counts() -> None:
    section = replace(_SECTION, orders=(), intents=(_record(_MAIN),))
    assert coverage(_ORDERS, section, _HELD) == Coverage(D("2"), D("90.0"))


@pytest.mark.parametrize("recorded", [True, False])
def test_a_guard_counts_and_gives_no_price(recorded) -> None:
    section = replace(_SECTION, orders=(), guards=(_record(_MAIN),) if recorded else ())
    covered = coverage(_ORDERS, section, _HELD, guards=() if recorded else (_MAIN,))
    assert covered == Coverage(D("2"), None)


def test_a_guard_on_the_wrong_side_or_going_does_not_count() -> None:
    section = replace(_SECTION, orders=(), guards=(_record(_MAIN),))
    assert coverage((_resting(_MAIN, side="BUY"),), section, _HELD).quantity == 0
    going = replace(_SECTION, orders=(), guards=(_record(_MAIN, cancel_requested=True),))
    assert coverage(_ORDERS, going, _HELD).quantity == 0
    limit = (_resting(_MAIN, order_type="LIMIT"),)
    assert coverage(limit, section, _HELD, guards={_MAIN}).quantity == 0


@pytest.mark.parametrize("where", ["orders", "intents", "guards"])
@pytest.mark.parametrize("against", [{"cancel_requested": True}, {"state": "retired"}])
def test_what_the_record_says_against_an_order_holds_whoever_names_it(where, against) -> None:
    """The slots know a guard found at a start, and not that its cancel was asked for."""
    section = replace(_SECTION, **{"orders": (), where: (_record(_MAIN, **against),)})
    assert coverage(_ORDERS, section, _HELD, guards={_MAIN}).quantity == 0


def test_an_exit_at_the_market_on_its_way_covers_what_it_takes() -> None:
    exits = (_resting(_MAIN, order_type="MARKET", trigger_price=None),)
    section = replace(_SECTION, orders=(_record(_MAIN, order_type="MARKET", trigger_price=None),))
    assert coverage(exits, section, _HELD) == Coverage(D("2"), None)
    assert coverage(exits, _FLAT, _HELD, guards={_MAIN}) == Coverage(D("2"), None)


def test_an_order_named_twice_counts_once() -> None:
    section = replace(_SECTION, intents=(_record(_MAIN),), guards=(_record(_MAIN),))
    assert coverage((*_ORDERS, *_ORDERS), section, _HELD).quantity == D("2")


def test_what_is_left_of_an_order_is_what_it_covers() -> None:
    assert coverage((_resting(_MAIN, leaves=D("0.5")),), _SECTION, _HELD).quantity == D("0.5")


@pytest.mark.parametrize(("is_long", "tightest"), [(True, "95"), (False, "90")])
def test_the_tightest_of_several_stops_gives_the_price(is_long, tightest) -> None:
    side = "SELL" if is_long else "BUY"
    section = replace(_SECTION, orders=(_record(_MAIN), _record(_OTHER)))
    orders = (
        _resting(_MAIN, side=side, trigger_price=D("90")),
        _resting(_OTHER, side=side, trigger_price=D("95")),
    )
    assert coverage(orders, section, replace(_HELD, is_long=is_long)).tightest == D(tightest)


# ---- the guard -----------------------------------------------------------------------------------


def _guard(held: HeldPosition, covered: Coverage, recorded: Decimal | None = None, **changes):
    options = {"max_loss_pct": D("0.2"), "tick_size": D("0.01"), **changes}
    return guard_for(held, covered, recorded=recorded, **options)


def test_nothing_missing_needs_no_guard() -> None:
    for quantity in ("2", "3"):
        covered = Coverage(D(quantity), D("90"))
        assert _guard(_HELD, covered, recorded=D("95")) is None


def test_a_guard_takes_what_is_missing_at_the_tightest_stops_price() -> None:
    for recorded in (None, D("90"), D("97")):
        guard = _guard(_HELD, Coverage(D("0.5"), D("95")), recorded)
        assert guard is not None
        assert (guard.quantity, guard.price) == (D("1.5"), D("95"))
        assert guard.source is PriceSource.RESTING


@pytest.mark.parametrize(
    ("is_long", "recorded", "price", "source"),
    [
        (True, "95", "95", PriceSource.RECORDED),
        (True, "80.02", "80.02", PriceSource.RECORDED),
        (True, "80.01", "80.01", PriceSource.EMERGENCY),
        (True, "70", "80.01", PriceSource.EMERGENCY),
        (True, None, "80.01", PriceSource.EMERGENCY),
        (False, "105", "105", PriceSource.RECORDED),
        (False, "119.98", "119.98", PriceSource.RECORDED),
        (False, "119.99", "119.99", PriceSource.EMERGENCY),
        (False, "130", "119.99", PriceSource.EMERGENCY),
        (False, None, "119.99", PriceSource.EMERGENCY),
    ],
)
def test_without_a_stop_the_guard_takes_the_recorded_price_if_it_is_tighter(
    is_long, recorded, price, source
) -> None:
    held = HeldPosition(is_long=is_long, quantity=D("2"), average=D("100"))
    guard = _guard(held, Coverage(D("0.5"), None), None if recorded is None else D(recorded))
    assert guard is not None
    assert (guard.quantity, guard.price, guard.source) == (D("1.5"), D(price), source)


def _slot_at(price: str | None, name: str = "position") -> SlotRecord:
    return SlotRecord(
        name=name,
        kind="position" if name == "position" else "part",
        quantity=D("2"),
        entry_quantity=D("2"),
        entry_average=D("100"),
        fallback_average=D("100"),
        carried_bound=None,
        carried_quantity=D("0"),
        stop_price=None if price is None else D(price),
        cost_source="fills",
    )


def test_the_recorded_stop_is_the_position_wide_ones_of_the_position_held() -> None:
    long, short = _HELD, replace(_HELD, is_long=False)
    recorded = _SECTION.position
    assert recorded is not None and recorded.side == "LONG"
    section = replace(_SECTION, slots=(_slot_at("97", "addon"), _slot_at("90")))
    assert recorded_stop(section, long) == D("90")
    assert recorded_stop(section, short) is None
    of_a_short = replace(section, position=replace(recorded, side="SHORT"))
    assert (recorded_stop(of_a_short, short), recorded_stop(of_a_short, long)) == (D("90"), None)
    # Its size and its average may have changed: it is the same position.
    assert recorded_stop(section, replace(long, quantity=D("5"), average=D("120"))) == D("90")


def test_with_no_position_no_slot_or_no_price_nothing_is_recorded() -> None:
    section = replace(_SECTION, slots=(_slot_at("90"),))
    assert recorded_stop(replace(section, position=None), _HELD) is None
    assert recorded_stop(replace(section, slots=()), _HELD) is None
    assert recorded_stop(replace(section, slots=(_slot_at("97", "addon"),)), _HELD) is None
    assert recorded_stop(replace(section, slots=(_slot_at(None),)), _HELD) is None


@pytest.mark.parametrize(
    ("is_long", "true_average", "reported", "price"),
    [
        (True, "100.165", "100.16", "98.17"),
        (False, "100.155", "100.16", "102.15"),
    ],
)
def test_without_a_stop_the_guard_is_inside_the_bound_of_the_true_average(
    is_long, true_average, reported, price
) -> None:
    held = HeldPosition(is_long=is_long, quantity=D("1"), average=D(reported))
    guard = _guard(held, Coverage(D("0"), None), max_loss_pct=D("0.02"))
    assert guard is not None and guard.source is PriceSource.EMERGENCY
    assert guard.price == D(price)
    if is_long:
        assert guard.price >= D(true_average) * D("0.98")
    else:
        assert guard.price <= D(true_average) * D("1.02")


# ---- the strategy's own orders, by their ids ------------------------------------------------------


def test_own_orders_are_told_by_their_ids() -> None:
    foreign = _id(5, owner=owner_token("Other-001"))
    found = own_slot_orders(
        (
            _resting(_PART),
            _resting(_MAIN, cancel_pending=True),
            _resting(foreign),
            _resting("manual-1"),
        ),
        _OWNER,
    )
    assert [(r.order_id, r.slot, r.cancel_requested) for r in found] == [
        (_MAIN, "position", True),
        (_PART, "addon", False),
    ]


# ---- numbering --------------------------------------------------------------------------------------


def test_numbering_continues_above_everything_seen() -> None:
    section = replace(_SECTION, intents=(_record(_id(5)),), guards=(_record(_id(9)),))
    assert continue_numbering(section, (_resting(_id(8)),), _OWNER) == (7, 10)
    assert continue_numbering(section, (_resting(_id(20)),), _OWNER) == (7, 21)
    assert continue_numbering(replace(section, next_sequence=40), (), _OWNER) == (7, 40)


def test_the_highest_cycle_seen_is_the_one_continued() -> None:
    assert continue_numbering(_SECTION, (_resting(_id(4, cycle=9)),), _OWNER) == (9, 5)
    assert continue_numbering(replace(_FLAT, cycle=0), (), _OWNER) == (0, 3)
    earlier = _resting(_id(50, cycle=5))
    assert continue_numbering(_SECTION, (earlier,), _OWNER) == (7, 3), "another cycle's"


def test_with_no_cycle_or_no_sequence_left_a_new_one_is_opened() -> None:
    assert continue_numbering(None, (_resting("manual-1"),), _OWNER) is None
    foreign = _id(5, owner=owner_token("Other-001"))
    assert continue_numbering(None, (_resting(foreign),), _OWNER) is None
    last = _id(SEQUENCE_LIMIT - 1)
    assert continue_numbering(None, (_resting(last),), _OWNER) is None


# ---- a fill nothing explains -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "filled", "after", "effect"),
    [
        ("0", "1", "1", FillEffect.ADDED),
        ("2", "1", "3", FillEffect.ADDED),
        ("-2", "-1", "-3", FillEffect.ADDED),
        ("2", "-1", "1", FillEffect.REDUCED),
        ("-2", "1", "-1", FillEffect.REDUCED),
        ("2", "-2", "0", FillEffect.CLOSED),
        ("2", "-3", "-1", FillEffect.TURNED),
        ("-2", "3", "1", FillEffect.TURNED),
        ("0", "1", "3", FillEffect.UNCLEAR),
        ("2", "-1", "2", FillEffect.UNCLEAR),
        ("2", "0", "2", FillEffect.UNCLEAR),
    ],
)
def test_a_fill_is_read_from_the_position_around_it(before, filled, after, effect) -> None:
    assert fill_effect(D(before), D(filled), D(after)) is effect
