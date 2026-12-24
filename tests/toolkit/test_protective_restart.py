"""A restart judged by the slot checkpoint, end to end on the in-memory strategy.

A first process trades and leaves its file; what the venue holds is then changed, or the
file is one from the middle of an event, and a second process starts on both. What is
asserted is what that process sends and cancels, what it leaves alone, what it writes,
and that nothing more happens on the next bar, timer, order event and restart.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from custos_toolkit_nautilus.adapter.coordinators import (
    CheckpointKeeper,
    OrderReconciler,
    ProtectiveStopCoordinator,
)
from custos_toolkit_nautilus.adapter.orders import OrderTracker
from custos_toolkit_nautilus.adapter.protective_checkpoint import (
    CHECKPOINT_NAME,
    OrderRecord,
    SectionRecord,
    encode_checkpoint,
)
from custos_toolkit_nautilus.adapter.protective_judgement import Finding
from custos_toolkit_nautilus.adapter.protective_order_ids import parse_slot_order_id
from custos_toolkit_nautilus.adapter.protective_replacement import RunDeclaration, RunEnvironment
from custos_toolkit_nautilus.adapter.protective_slots import (
    POSITION_SLOT,
    ProtectiveSlots,
    StopAction,
)
from custos_toolkit_nautilus.adapter.strategy_core import BlockReason, BlockReasons
from nautilus_trader.model import ClientOrderId, InstrumentId, OrderSide, OrderType, Price

from tests.toolkit._protective_harness import (
    REGISTERED_RUN,
    accept,
    cancel_confirmed,
    close,
    fill,
    reject,
    stops,
)
from tests.toolkit._strategy_harness import Harness
from tests.toolkit.test_protective_checkpoint_keeper import (
    _KEY,
    _disk,
    _enter,
    _failing_writes,
    _opened,
    _second_instrument,
    _section,
    _with_reasons,
    _working_writes,
)

D = Decimal
_SECOND = 1_000_000_000
_QUARANTINED = (BlockReason.QUARANTINED, _KEY)
# What a stop from the position's average of 100 comes to with max_loss_pct 0.2: the
# bound at 80, a tick inside.
_EMERGENCY = D("80.01")
# The stop price the file has for the position; tighter, so it is what a guard takes.
_RECORDED = D("90.00")


# ---- the two processes ---------------------------------------------------------------


def _long_of_two(tmp_path: Path, **options) -> tuple[Harness, Path, NS]:
    """The first process: a long of 2 at 100, its stop for 2 at 90 accepted."""
    h, directory, _ = _opened(tmp_path, **options)
    _enter(h, "2", held="2")
    (stop,) = stops(h)
    accept(h, stop)
    with h._checkpoint.event():
        pass
    return h, directory, stop


def _restart(
    h: Harness,
    directory: Path | None,
    *,
    confirmed: bool = False,
    writer: Callable | None = None,
    also: Callable[[Harness], None] = lambda _h: None,
) -> BlockReasons:
    """A fresh process a few seconds on: the cache holds what still rests at the venue,
    without tags and without a word of cancels under way."""
    h._checkpoint.close()
    h.now_ns += 5 * _SECOND
    h.orders = {key: order for key, order in h.orders.items() if order.is_open}
    for order in h.orders.values():
        order.tags = None
        order.is_pending_cancel = False
    h.sent, h.cancelled, h.queried = [], [], []
    h.ctx.protective_slots = ProtectiveSlots()
    h.ctx.order_tracker = OrderTracker()
    h.clock.alerts.clear()
    h._checkpoint = CheckpointKeeper(h)
    h._protective_stops = ProtectiveStopCoordinator(h)
    h._reconciliation_confirmed = "binance_perpetual" if confirmed else None
    reasons = _with_reasons(h)
    also(h)
    if directory is not None:
        h._checkpoint.open(directory)
        if writer is not None:
            h._checkpoint.writer = writer
    with h._checkpoint.event():
        h._checkpoint.restore_numbering()
        OrderReconciler(h).recover_from_existing_positions()
        h._checkpoint.after_recovery()
    return reasons


def _edit(directory: Path, change: Callable[[SectionRecord], SectionRecord]) -> None:
    """The file as another moment would have left it."""
    disk = _disk(directory)
    (section,) = disk.sections
    path = directory / CHECKPOINT_NAME
    path.write_bytes(encode_checkpoint(replace(disk, sections=(change(section),))))


def _venue_order(
    h: Harness,
    order_id: str,
    quantity: str = "2",
    price: str = "90.00",
    side: OrderSide = OrderSide.SELL,
    reduce_only: bool = True,
) -> NS:
    """An order resting at the venue that the strategy has not placed in this process."""
    order = h.order(
        OrderType.STOP_MARKET,
        client_order_id=ClientOrderId(order_id),
        quantity=h.instrument.make_qty(D(quantity)),
        order_side=side,
        reduce_only=reduce_only,
        trigger_price=Price.from_str(price),
    )
    order.is_open = True
    return order


def _bar(h: Harness) -> None:
    h._protective_stops.maintain(h.ctx)


def _placed(h: Harness) -> list[tuple[Decimal, Decimal | None]]:
    """What this process sent: each order's quantity and trigger price (None: a market
    order)."""
    return [
        (
            order.quantity.as_decimal(),
            None if order.trigger_price is None else order.trigger_price.as_decimal(),
        )
        for order in h.sent
    ]


def _record(stop: NS, **changes: object) -> OrderRecord:
    return replace(
        OrderRecord(
            order_id=str(stop.client_order_id),
            slot=POSITION_SLOT,
            side="SELL",
            order_type="STOP_MARKET",
            trigger_price=D("90.00"),
            quantity=D("2"),
            leaves=D("2"),
        ),
        **changes,
    )


def _next_id(stop: NS, step: int = 1, slot: str = POSITION_SLOT) -> str:
    """An id this strategy would have given a later order of the same position."""
    parsed = parse_slot_order_id(str(stop.client_order_id))
    assert parsed is not None
    return replace(parsed, sequence=parsed.sequence + step, slot=slot).encode()


def _highest(section: SectionRecord, h: Harness, but: list[NS]) -> tuple[int, int]:
    """The highest cycle and sequence seen before this process sent anything."""
    keys = [r.order_id for r in (*section.orders, *section.intents, *section.guards)]
    keys += [str(key) for key in h.orders]
    skipped = {str(order.client_order_id) for order in but}
    seen = [parse_slot_order_id(key) for key in keys if key not in skipped]
    return max(((p.cycle, p.sequence) for p in seen if p is not None), default=(-1, -1))


def _assert_held_closed(
    h: Harness,
    directory: Path,
    reasons: BlockReasons,
    finding: Finding,
    guards: list[tuple[Decimal, Decimal | None]],
) -> None:
    """The instrument failed closed for ``finding``: ``guards`` went out and nothing else
    did, now or later."""
    section = _section(directory)
    assert section.state == "quarantined"
    assert section.quarantine_reason is not None
    assert section.quarantine_reason.startswith(finding.value)
    assert _QUARANTINED in reasons.active()
    assert _placed(h) == guards
    assert h.cancelled == []
    sent = list(h.sent)
    assert [g.order_id for g in section.guards] == [str(o.client_order_id) for o in sent]
    for order in sent:
        numbered = parse_slot_order_id(str(order.client_order_id))
        assert numbered is not None
        assert (numbered.cycle, numbered.sequence) > _highest(section, h, sent)
        assert order.side is (OrderSide.SELL if h.position.is_long else OrderSide.BUY)
        assert order.is_reduce_only

    # A later bar, a timer, an order event: what is on its way is not placed again.
    _bar(h)
    h.clock.advance(60 * _SECOND)
    for order in sent:
        accept(h, order)
    _bar(h)
    decision = h._protective_stops.protect(h.ctx, D("95"))
    assert decision.action is StopAction.REFUSED
    assert h.sent == sent and h.cancelled == []

    # One more restart finds what this one left and adds nothing.
    reason, resting = section.quarantine_reason, {k for k, o in h.orders.items() if o.is_open}
    again = _restart(h, directory)
    assert h.sent == [] and h.cancelled == []
    assert {k for k, o in h.orders.items() if o.is_open} == resting
    assert _section(directory).quarantine_reason == reason
    assert _QUARANTINED in again.active()


# ---- everything as recorded ------------------------------------------------------------


def test_what_is_as_recorded_is_taken_back_and_goes_on(tmp_path) -> None:
    h, directory, stop = _long_of_two(tmp_path, run=REGISTERED_RUN)
    before = _section(directory)
    reasons = _restart(h, directory)
    assert not reasons
    assert h.sent == [] and h.cancelled == []
    after = _section(directory)
    assert (after.state, after.position, after.slots, after.orders, after.cycle) == (
        "open",
        before.position,
        before.slots,
        before.orders,
        before.cycle,
    )
    _bar(h)
    assert h.sent == []
    # The cost is known again, so a stated loosening goes where it would have gone.
    decision = h._protective_stops.protect(h.ctx, D("85"), loosen_reason="wider for the night")
    assert (decision.action, decision.price) == (StopAction.REPLACE, D("85.00"))
    (new,) = h.sent
    numbered, old = (
        parse_slot_order_id(str(new.client_order_id)),
        parse_slot_order_id(str(stop.client_order_id)),
    )
    assert numbered is not None and old is not None
    assert numbered.cycle == old.cycle and numbered.sequence > old.sequence
    accept(h, new)
    assert h.cancelled == [stop.client_order_id]


def test_a_part_is_taken_back_with_its_own_quantity_cost_and_stop(tmp_path) -> None:
    h, directory, _ = _long_of_two(tmp_path, run=REGISTERED_RUN, prices={"addon": D("104")})
    _enter(h, "1", held="3", slot="addon", price="110")
    h.clock.fire("protective-cover-")
    for order in stops(h):
        if not order.is_open:
            accept(h, order)
    before = _section(directory)
    h.position.avg_px_open = 103.33
    assert not _restart(h, directory)
    assert h.sent == [] and h.cancelled == []
    after = _section(directory)
    assert (after.slots, after.orders) == (before.slots, before.orders)
    part = next(o for key, o in h.orders.items() if str(key).endswith("addon"))
    fill(h, part, "1", position_left="2", price="104")
    slots = h.ctx.protective_slots
    assert slots.parts == {} and slots.position.quantity == D("2")


@pytest.mark.parametrize("source", ["fills", "carried"])
def test_a_cost_only_carried_still_bounds_a_loosening_after_a_restart(tmp_path, source) -> None:
    h, directory, _ = _long_of_two(tmp_path, run=REGISTERED_RUN)

    def carried(section: SectionRecord) -> SectionRecord:
        (slot,) = section.slots
        slot = replace(
            slot,
            cost_source=source,
            carried_bound=D("90.00") if source == "carried" else None,
            carried_quantity=D("2") if source == "carried" else D("0"),
            entry_quantity=D("0") if source == "carried" else D("2"),
        )
        return replace(section, slots=(slot,))

    _edit(directory, carried)
    assert not _restart(h, directory)
    assert _section(directory).slots[0].cost_source == source
    decision = h._protective_stops.protect(h.ctx, D("85"), loosen_reason="a stated one")
    assert decision.action is (StopAction.REPLACE if source == "fills" else StopAction.UNCHANGED)


def test_the_toolkits_average_survives_two_restarts_and_an_add_between(tmp_path) -> None:
    """The venue rounds its average to a tick at every restart; the recorded one is never
    replaced by it, so the difference does not build up."""
    h, directory, _ = _opened(tmp_path)
    _enter(h, "1", price="100.10", held="1")
    accept(h, stops(h)[0])
    _enter(h, "2", price="100.20", held="3")
    h.clock.fire("protective-cover-")
    accept(h, stops(h)[1])
    first = (D("100.10") + D("100.20") * 2) / 3
    h.position.avg_px_open = 100.17
    assert not _restart(h, directory)
    assert h.ctx.protective_slots.held_average == first

    h._protective_stops.clock = None
    _enter(h, "1", price="100.21", held="4")
    h.clock.fire("protective-cover-")
    accept(h, h.sent[-1])
    second = (first * 3 + D("100.21")) / 4
    h.position.avg_px_open = 100.18
    assert not _restart(h, directory)
    assert h.ctx.protective_slots.held_average == second
    position = _section(directory).position
    assert position is not None and position.average == second

    h.position.avg_px_open = 100.19  # more than half a tick from 100.1775
    reasons = _restart(h, directory)
    _assert_held_closed(h, directory, reasons, Finding.POSITION_AVERAGE, [])


# ---- one difference at a time ------------------------------------------------------------

Change = Callable[[Harness, Path, NS], None]


def _venue(**changes: object) -> Change:
    return lambda _h, _d, stop: vars(stop).update(changes)


def _file(change: Callable[[SectionRecord, NS], SectionRecord]) -> Change:
    return lambda _h, directory, stop: _edit(directory, lambda s: change(s, stop))


def _with_another(where: str, **changes: object) -> Change:
    """The file names one more order, which is not at the venue."""

    def change(section: SectionRecord, stop: NS) -> SectionRecord:
        other = _record(stop, order_id=_next_id(stop), **changes)
        return replace(section, **{where: (*getattr(section, where), other)})

    return _file(change)


def _held(**changes: object) -> Change:
    return lambda h, _d, _s: vars(h.position).update(changes)


def _was_flat(h: Harness, directory: Path, stop: NS) -> None:
    close(stop)
    _edit(
        directory,
        lambda s: replace(s, state="flat", position=None, cycle=None, slots=(), orders=()),
    )


def _qty(text: str):
    from nautilus_trader.model import Quantity

    return Quantity.from_str(text)


_DIFFERENCES: list[tuple[str, Change, Finding, list]] = [
    (
        "no file",
        lambda _h, d, _s: (d / CHECKPOINT_NAME).unlink(),
        Finding.NO_RECORD,
        [],
    ),
    (
        "no file and no stop",
        lambda _h, d, s: ((d / CHECKPOINT_NAME).unlink(), close(s)),
        Finding.NO_RECORD,
        [(D("2"), _EMERGENCY)],
    ),
    (
        "a stranger",
        lambda h, _d, _s: _venue_order(h, "manual-1", "1"),
        Finding.STRANGER,
        [],
    ),
    ("side", _venue(side=OrderSide.BUY), Finding.SIDE_CHANGED, [(D("2"), _RECORDED)]),
    ("type", _venue(order_type=OrderType.MARKET), Finding.TYPE_CHANGED, []),
    (
        "trigger price",
        _venue(trigger_price=Price.from_str("91.00")),
        Finding.TRIGGER_CHANGED,
        [],
    ),
    ("quantity", _venue(quantity=_qty("3.000")), Finding.QUANTITY_CHANGED, []),
    (
        "more left",
        _file(lambda s, stop: replace(s, orders=(_record(stop, leaves=D("1")),))),
        Finding.LEAVES_GREW,
        [],
    ),
    (
        "less left",
        _venue(leaves_qty=_qty("1.500")),
        Finding.LEAVES_SHRANK,
        [(D("0.5"), D("90.00"))],
    ),
    (
        "the stop gone",
        lambda _h, _d, s: close(s),
        Finding.ORDER_GONE,
        [(D("2"), _RECORDED)],
    ),
    ("a superseded stop gone", _with_another("orders", state="superseded"), Finding.ORDER_GONE, []),
    ("a retired stop gone", _with_another("orders", state="retired"), Finding.ORDER_GONE, []),
    ("a guard gone", _with_another("guards"), Finding.ORDER_GONE, []),
    ("a stop written ahead gone", _with_another("intents"), Finding.INTENT_GONE, []),
    ("opened while down", _was_flat, Finding.OPENED, [(D("2"), _EMERGENCY)]),
    (
        "on the other side",
        _held(is_long=False, is_short=True),
        Finding.TURNED,
        [(D("2"), D("119.99"))],
    ),
    ("larger", _held(quantity=D("3")), Finding.POSITION_QUANTITY, [(D("1"), D("90.00"))]),
    ("smaller", _held(quantity=D("1.5")), Finding.POSITION_QUANTITY, []),
    ("average", _held(avg_px_open=100.02), Finding.POSITION_AVERAGE, []),
]


@pytest.mark.parametrize(
    ("change", "finding", "guards"),
    [row[1:] for row in _DIFFERENCES],
    ids=[row[0] for row in _DIFFERENCES],
)
def test_one_difference_leaves_everything_and_guards_what_is_missing(
    tmp_path, change, finding, guards
) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    change(h, directory, stop)
    reasons = _restart(h, directory)
    _assert_held_closed(h, directory, reasons, finding, guards)


_UNUSABLE = [
    ("not json", lambda data: data[: len(data) // 2]),
    ("another version", lambda data: data.replace(b'"format": 1', b'"format": 2')),
    ("another strategy", lambda data: data.replace(b'"Harness-000"', b'"Harness-001"')),
    ("another owner", lambda data: data.replace(b'"owner": "', b'"owner": "x')),
]


@pytest.mark.parametrize("stop_rests", [True, False])
@pytest.mark.parametrize("spoil", [row[1] for row in _UNUSABLE], ids=[row[0] for row in _UNUSABLE])
def test_a_file_that_cannot_be_used_is_left_and_the_position_guarded(
    tmp_path, spoil, stop_rests
) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    path = directory / CHECKPOINT_NAME
    path.write_bytes(spoil(path.read_bytes()))
    spoiled = path.read_bytes()
    if not stop_rests:
        close(stop)
    reasons = _restart(h, directory)
    both = frozenset({_QUARANTINED, (BlockReason.PERSISTENCE_UNAVAILABLE, None)})
    assert reasons.active() == both
    assert _placed(h) == ([] if stop_rests else [(D("2"), _EMERGENCY)])
    for order in h.sent:
        accept(h, order)
    sent = list(h.sent)
    _bar(h)
    h.clock.advance(60 * _SECOND)
    assert h.sent == sent and h.cancelled == []
    assert path.read_bytes() == spoiled
    # The guard is told by its id the next time, there being no record of it.
    reasons = _restart(h, directory)
    assert reasons.active() == both
    assert h.sent == [] and h.cancelled == []
    # It is held in memory only: a reset leaves the next start to judge what is there.
    h._checkpoint.reset()
    assert not reasons and not h._checkpoint.is_quarantined(h.ctx)


def test_with_an_unusable_file_a_flat_instrument_is_not_quarantined(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    (directory / CHECKPOINT_NAME).write_bytes(b"{")
    reasons = _restart(h, directory)
    assert reasons.active() == frozenset({(BlockReason.PERSISTENCE_UNAVAILABLE, None)})


# ---- a position that is gone ---------------------------------------------------------------


def _gone(h: Harness) -> None:
    h.positions = []
    h.position.quantity = D("0")


def test_a_position_confirmed_gone_has_its_stops_cancelled_each_written_ahead(tmp_path) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    foreign = _venue_order(h, "manual-1", "1")
    _gone(h)
    marked: list[set[str]] = []

    def watch(harness: Harness) -> None:
        original = harness.cancel_order

        def cancel(order: NS) -> None:
            marked.append({o.order_id for o in _section(directory).orders if o.cancel_requested})
            original(order)

        harness.cancel_order = cancel

    reasons = _restart(h, directory, confirmed=True, also=watch)
    assert not reasons
    assert h.cancelled == [stop.client_order_id] and h.sent == []
    assert marked == [{str(stop.client_order_id)}]
    section = _section(directory)
    assert section.state == "flat"
    assert [(o.order_id, o.state) for o in section.orders] == [
        (str(stop.client_order_id), "retired")
    ]
    cancel_confirmed(h, stop)
    assert _section(directory).orders == ()
    assert foreign.is_open and not foreign.is_pending_cancel
    # The next position numbers above this one's.
    _enter(h, "1", held="1")
    taken = parse_slot_order_id(str(h.sent[-1].client_order_id))
    old = parse_slot_order_id(str(stop.client_order_id))
    assert taken is not None and old is not None and taken.cycle > old.cycle


def test_a_report_of_no_position_nothing_confirms_fails_closed(tmp_path) -> None:
    """An adapter whose query failed reports the same."""
    h, directory, _ = _long_of_two(tmp_path)
    _gone(h)
    reasons = _restart(h, directory)
    _assert_held_closed(h, directory, reasons, Finding.FLAT_UNCONFIRMED, [])


def test_an_instrument_flat_before_and_now_starts_unconfirmed_time_after_time(
    tmp_path,
) -> None:
    h, directory, _ = _opened(tmp_path)
    for _ in range(3):
        assert not _restart(h, directory)
        assert _section(directory).state == "flat"
    assert h.sent == [] and h.cancelled == []
    _enter(h, "1", held="1")
    assert _placed(h) == [(D("1"), D("90.00"))]


def test_flat_before_with_a_stop_still_there_fails_closed_unconfirmed(tmp_path) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    _was_flat(h, directory, stop)
    stop.is_open, stop.is_closed = True, False
    _gone(h)
    reasons = _restart(h, directory)
    _assert_held_closed(h, directory, reasons, Finding.FLAT_UNCONFIRMED, [])
    assert stop.is_open


def test_a_position_that_had_just_opened_is_not_taken_for_none(tmp_path) -> None:
    """Its first stop was written ahead and its event never committed: the file says
    flat, and that there was something to protect."""
    h, directory, _ = _opened(tmp_path)

    def enter(take: Callable[[], None]) -> None:
        _at_send(h, take)
        _enter(h, "2", held="2")

    at_crash = _file_at(directory, enter)
    (stop,) = stops(h)
    close(stop)
    _gone(h)
    h._checkpoint.close()
    _crashed_with(directory, at_crash)
    assert _section(directory).state == "flat"
    reasons = _restart(h, directory)
    _assert_held_closed(h, directory, reasons, Finding.FLAT_UNCONFIRMED, [])
    assert not _restart(h, directory, confirmed=True)


def test_a_confirmation_for_another_venue_confirms_nothing(tmp_path) -> None:
    h, directory, _ = _long_of_two(tmp_path)
    _gone(h)
    h.config.trading.connector = "okx_perpetual"
    assert _QUARANTINED in _restart(h, directory, confirmed=True).active()
    assert h.cancelled == []


def _quarantined(tmp_path: Path) -> tuple[Harness, Path, NS, BlockReasons]:
    """A position whose restart failed closed: one more bought while the process was down,
    guarded at the stop's price."""
    h, directory, stop = _long_of_two(tmp_path)
    h.position.quantity = D("3")
    reasons = _restart(h, directory)
    accept(h, h.sent[0])
    return h, directory, stop, reasons


@pytest.mark.parametrize("dust", [False, True])
def test_a_quarantine_ends_at_a_start_that_is_confirmed_flat_with_nothing_resting(
    tmp_path, dust
) -> None:
    h, directory, _, _ = _quarantined(tmp_path)
    for order in list(h.orders.values()):
        close(order)
    if dust:
        h.position.quantity = D("0.0004")
    else:
        _gone(h)
    assert _QUARANTINED in _restart(h, directory).active(), "nothing confirms it"
    assert not _restart(h, directory, confirmed=True)
    assert _section(directory).state == "flat"
    assert h.sent == []


@pytest.mark.parametrize("what_is_left", ["a stop", "a position"])
def test_a_quarantine_outlasts_a_confirmed_start_while_anything_is_left(
    tmp_path, what_is_left
) -> None:
    h, directory, stop, _ = _quarantined(tmp_path)
    if what_is_left == "a stop":
        _gone(h)
    reasons = _restart(h, directory, confirmed=True)
    _assert_held_closed_still(h, reasons)
    assert stop.is_open


def _assert_held_closed_still(h: Harness, reasons: BlockReasons) -> None:
    assert _QUARANTINED in reasons.active()
    assert h.sent == [] and h.cancelled == []


# ---- by hand ---------------------------------------------------------------------------------


def test_an_operators_word_ends_a_quarantine_only_with_nothing_there(tmp_path) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    reasons = _restart(h, directory)
    recovery = h._protective_stops.recovery
    assert not recovery.confirm_flat(h.instrument.id), "it is not quarantined"

    h.position.quantity = D("3")
    reasons = _restart(h, directory)
    recovery = h._protective_stops.recovery
    assert not recovery.confirm_flat(h.instrument.id), "a position is open"
    _gone(h)
    assert not recovery.confirm_flat(h.instrument.id), "stops still rest"
    assert _QUARANTINED in reasons.active() and h.cancelled == []
    for order in list(h.orders.values()):
        close(order)
    assert recovery.confirm_flat(h.instrument.id)
    assert not reasons
    assert _section(directory).state == "flat"
    assert h.ctx.protective_slots.tracked_order_ids() == []
    assert not recovery.confirm_flat(InstrumentId.from_str("ETH-USDT.OKX"))
    # What opens next is traded and protected as ever.
    _enter(h, "1", held="1")
    assert _placed(h)[-1] == (D("1"), D("90.00"))
    assert _section(directory).state == "open"


# ---- from the middle of an event -----------------------------------------------------------------


def _file_at(directory: Path, when: Callable[[Callable[[], None]], None]) -> bytes:
    """The file's bytes at the moment ``when`` calls what it is given."""
    taken: list[bytes] = []
    when(lambda: taken.append((directory / CHECKPOINT_NAME).read_bytes()))
    return taken[0]


def _crashed_with(directory: Path, data: bytes) -> None:
    (directory / CHECKPOINT_NAME).write_bytes(data)


def _at_send(h: Harness, action: Callable[[], None]) -> None:
    original = h.submit_order

    def submit(order: NS) -> None:
        action()
        original(order)

    h.submit_order = submit


@pytest.mark.parametrize("sent", [False, True])
def test_a_crash_around_the_first_stop_of_a_position(tmp_path, sent) -> None:
    """Written ahead and not sent: nothing covers the position. Sent and accepted, and the
    event never committed: the stop covers it all, and is not placed a second time."""
    h, directory, _ = _opened(tmp_path)

    def enter(take: Callable[[], None]) -> None:
        _at_send(h, take)
        _enter(h, "2", held="2")

    at_crash = _file_at(directory, enter)
    (stop,) = stops(h)
    if sent:
        stop.is_open = True
    else:
        close(stop)
    h._checkpoint.close()
    _crashed_with(directory, at_crash)
    reasons = _restart(h, directory)
    if sent:
        _assert_held_closed(h, directory, reasons, Finding.OPENED, [])
    else:
        _assert_held_closed(h, directory, reasons, Finding.INTENT_GONE, [(D("2"), _EMERGENCY)])


@pytest.mark.parametrize("sent", [False, True])
def test_a_crash_around_the_second_stop_of_one_event(tmp_path, sent) -> None:
    h, directory, _ = _opened(tmp_path, prices={"addon": D("104")})
    files: list[bytes] = []
    _at_send(h, lambda: files.append((directory / CHECKPOINT_NAME).read_bytes()))
    with h._checkpoint.event():
        _enter(h, "2", held="2")
        _enter(h, "1", held="3", slot="addon", price="110")
    main, part = stops(h)
    main.is_open = True
    part.is_open = sent
    part.is_closed = not sent
    h._checkpoint.close()
    _crashed_with(directory, files[1])
    reasons = _restart(h, directory)
    finding = Finding.OPENED if sent else Finding.INTENT_GONE
    # A part's stop covers its part, not the position: the guard is for what the
    # position-wide stop lacks either way.
    _assert_held_closed(h, directory, reasons, finding, [(D("1"), D("90.00"))])


def _tightening(tmp_path: Path) -> tuple[Harness, Path, NS, NS, bytes, bytes]:
    """The stop at 90 is being replaced by one at 95: the files as the new stop was sent
    and as that event was committed."""
    h, directory, old = _long_of_two(tmp_path, run=REGISTERED_RUN)

    def ask(take: Callable[[], None]) -> None:
        _at_send(h, take)
        with h._checkpoint.event():
            h._protective_stops.protect(h.ctx, D("95"))

    written_ahead = _file_at(directory, ask)
    new = stops(h)[-1]
    return h, directory, old, new, written_ahead, (directory / CHECKPOINT_NAME).read_bytes()


@pytest.mark.parametrize("where", ["intents", "orders"])
def test_a_replacement_found_with_both_stops_resting_is_finished(tmp_path, where) -> None:
    h, directory, old, new, written_ahead, committed = _tightening(tmp_path)
    new.is_open = True
    h._checkpoint.close()
    _crashed_with(directory, written_ahead if where == "intents" else committed)
    section = _section(directory)
    assert str(new.client_order_id) in {o.order_id for o in getattr(section, where)}
    assert not section.replacements[0].accepted

    assert not _restart(h, directory)
    slots = h.ctx.protective_slots
    assert slots.position.stop_price == D("95.00")
    assert h.cancelled == [old.client_order_id] and h.sent == []
    after = _section(directory)
    assert {o.order_id: (o.state, o.cancel_requested) for o in after.orders} == {
        str(old.client_order_id): ("superseded", True),
        str(new.client_order_id): ("live", False),
    }
    cancel_confirmed(h, old)
    assert _section(directory).replacements == ()
    _bar(h)
    assert h.sent == []


def test_a_replacement_accepted_and_not_finished_goes_on_cancelling(tmp_path) -> None:
    h, directory, old, new, _, _ = _tightening(tmp_path)
    accept(h, new)
    assert _section(directory).replacements[0].accepted
    assert not _restart(h, directory)
    assert h.cancelled == [old.client_order_id] and h.sent == []
    assert h.ctx.protective_slots.position.stop_price == D("95.00")


def test_a_request_that_waited_behind_a_replacement_runs_after_the_restart(tmp_path) -> None:
    h, directory, old, new, _, _ = _tightening(tmp_path)
    with h._checkpoint.event():
        assert h._protective_stops.protect(h.ctx, D("97")).action is StopAction.QUEUED
    new.is_open = True
    assert not _restart(h, directory)
    assert h.sent == []
    cancel_confirmed(h, old)
    assert _placed(h) == [(D("2"), D("97.00"))]


def test_a_crash_between_an_old_stops_cancel_and_its_commit(tmp_path) -> None:
    """Written ahead, both still resting: cancelled again. Gone meanwhile: nothing says
    whether it was cancelled or filled, so it fails closed, and the new stop covers."""
    for gone in (False, True):
        directory = tmp_path / str(gone)
        directory.mkdir()
        h, files, old, new, _, _ = _tightening(directory)
        taken: list[bytes] = []
        original = h.cancel_order

        def cancel(order: NS, taken=taken, files=files, original=original) -> None:
            taken.append((files / CHECKPOINT_NAME).read_bytes())
            original(order)

        h.cancel_order = cancel
        accept(h, new)
        h.cancel_order = original
        h._checkpoint.close()
        _crashed_with(files, taken[0])
        if gone:
            close(old)
        reasons = _restart(h, files)
        if gone:
            _assert_held_closed(h, files, reasons, Finding.ORDER_GONE, [])
        else:
            assert not reasons
            assert h.cancelled == [old.client_order_id]
            assert h.ctx.protective_slots.position.stop_price == D("95.00")


def test_a_replacement_given_up_is_not_taken_over_by_a_restart(tmp_path) -> None:
    """The new stop's cancel was written and the process stopped: were it taken over, the
    old stop would be cancelled as well and nothing would be left."""
    h, directory, old, new, _, _ = _tightening(tmp_path)
    taken: list[bytes] = []
    original = h.cancel_order

    def cancel(order: NS) -> None:
        taken.append((directory / CHECKPOINT_NAME).read_bytes())
        original(order)

    h.cancel_order = cancel
    h.clock.advance(31 * _SECOND)
    h.cancel_order = original
    new.is_open = True  # accepted late, before the cancel arrived
    h._checkpoint.close()
    _crashed_with(directory, taken[0])
    assert _section(directory).replacements[0].abandoned
    assert not _restart(h, directory)
    assert h.cancelled == [new.client_order_id] and h.sent == []
    slots = h.ctx.protective_slots
    assert slots.position.stop_price == D("90.00") and slots.replacements() == {}
    cancel_confirmed(h, new)
    _bar(h)
    assert h.sent == [] and h.cancelled == [new.client_order_id]
    assert old.is_open


@pytest.mark.parametrize("said", ["its cancel", "its giving up"])
def test_either_word_that_a_new_stop_goes_keeps_it_from_taking_over(tmp_path, said) -> None:
    h, directory, old, new, _, _ = _tightening(tmp_path)
    new.is_open = True
    h._checkpoint.close()

    def going(section: SectionRecord) -> SectionRecord:
        if said == "its giving up":
            (replacement,) = section.replacements
            return replace(section, replacements=(replace(replacement, abandoned=True),))
        return replace(
            section,
            orders=tuple(
                replace(o, cancel_requested=o.order_id == str(new.client_order_id))
                for o in section.orders
            ),
        )

    _edit(directory, going)
    assert not _restart(h, directory)
    assert h.cancelled == [new.client_order_id]
    assert h.ctx.protective_slots.position.stop_price == D("90.00")
    assert old.is_open and not old.is_pending_cancel


@pytest.mark.parametrize("version", ["old", "new"])
def test_a_crash_before_the_directory_was_synced_leaves_either_version_safe(
    tmp_path, version
) -> None:
    h, directory, old = _long_of_two(tmp_path, run=REGISTERED_RUN)
    before = (directory / CHECKPOINT_NAME).read_bytes()
    with h._checkpoint.event():
        h._protective_stops.protect(h.ctx, D("95"))
    new = stops(h)[-1]
    new.is_open = True
    h._checkpoint.close()
    if version == "old":
        _crashed_with(directory, before)
    reasons = _restart(h, directory)
    if version == "old":
        _assert_held_closed(h, directory, reasons, Finding.STRANGER, [])
    else:
        assert not reasons and h.cancelled == [old.client_order_id]


def test_a_crash_after_writes_failed_for_several_events_fails_closed(tmp_path) -> None:
    h, directory, _ = _long_of_two(tmp_path)
    _failing_writes(h)
    _enter(h, "1", held="3")
    h.clock.fire("protective-cover-")
    delta = stops(h)[-1]
    delta.is_open = True
    _enter(h, "1", held="4")
    _working_writes(h)
    reasons = _restart(h, directory)
    # The stop sent unwritten is not one the file vouches for: it rests and is not counted.
    _assert_held_closed(h, directory, reasons, Finding.STRANGER, [(D("2"), D("90.00"))])


@pytest.mark.parametrize("state", ["live", "retired", "superseded"])
def test_a_cancel_asked_before_the_restart_is_asked_again(tmp_path, state) -> None:
    """A second stop at the venue, on its way out when the process stopped."""
    h, directory, stop = _long_of_two(tmp_path)
    leaving = _venue_order(h, _next_id(stop))
    _edit(
        directory,
        lambda s: replace(
            s,
            next_sequence=s.next_sequence + 2,
            orders=(
                *s.orders,
                _record(leaving, state=state, cancel_requested=state != "superseded"),
            ),
        ),
    )
    assert not _restart(h, directory)
    assert h.cancelled == [leaving.client_order_id] and h.sent == []
    cancel_confirmed(h, leaving)
    assert [o.order_id for o in _section(directory).orders] == [str(stop.client_order_id)]


def _no_space(_directory, _data: bytes) -> None:
    raise OSError(28, "No space left on device")


def test_a_cancel_asked_before_the_restart_stays_on_file_while_it_cannot_be_sent(tmp_path) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    _edit(directory, lambda s: replace(s, orders=(_record(stop, cancel_requested=True),)))
    _restart(h, directory, writer=_no_space)
    assert h.cancelled == []
    _working_writes(h)
    with h._checkpoint.event():
        pass
    asked = {o.order_id: o.cancel_requested for o in _section(directory).orders}
    assert asked[str(stop.client_order_id)] and h.cancelled == []


def test_the_stops_of_a_position_confirmed_gone_go_even_unwritten(tmp_path) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    _gone(h)
    _restart(h, directory, confirmed=True, writer=_no_space)
    assert h.cancelled == [stop.client_order_id]


def test_a_stop_on_its_way_out_does_not_count_as_the_slots_cover(tmp_path) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    _edit(directory, lambda s: replace(s, orders=(_record(stop, cancel_requested=True),)))
    assert not _restart(h, directory)
    assert h.cancelled == [stop.client_order_id]
    assert _placed(h) == [(D("2"), D("90.00"))]


# ---- the guard ---------------------------------------------------------------------------------------


def _naked(tmp_path: Path) -> tuple[Harness, Path, NS, BlockReasons]:
    """A restart that finds the stop gone: the guard for 2 is on its way."""
    h, directory, stop = _long_of_two(tmp_path)
    close(stop)
    reasons = _restart(h, directory)
    (guard,) = h.sent
    return h, directory, guard, reasons


def test_a_guard_on_its_way_is_counted_for_all_it_was_sent_for(tmp_path) -> None:
    h, _directory, guard, _ = _naked(tmp_path)
    _bar(h)
    assert h.sent == [guard]
    del h.orders[guard.client_order_id]  # the cache has yet to hear of it
    h._protective_stops.quarantine.guard(h.ctx)
    assert h.sent == [guard]


def test_a_refused_guard_waits_out_a_cooldown_and_is_placed_again(tmp_path) -> None:
    h, directory, guard, _ = _naked(tmp_path)
    reject(h, guard)
    _bar(h)
    assert h.sent == [guard]
    assert _section(directory).guards == ()
    h.now_ns += 31 * _SECOND
    _bar(h)
    assert _placed(h) == [(D("2"), _RECORDED)] * 2
    assert h.sent[1].client_order_id != guard.client_order_id
    assert [g.order_id for g in _section(directory).guards] == [str(h.sent[1].client_order_id)]


def test_a_guard_refused_locally_waits_out_the_same_cooldown(tmp_path) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    close(stop)
    original = h.submit_order

    def refuse(harness: Harness) -> None:
        harness.submit_order = lambda order: (original(order), False)[1]

    _restart(h, directory, also=refuse)
    h.submit_order = original
    for order in h.sent:
        close(order)
    _bar(h)
    assert len(h.sent) == 1
    h.now_ns += 31 * _SECOND
    _bar(h)
    assert len(h.sent) == 2


def test_a_guard_that_would_trigger_at_once_leaves_at_the_market(tmp_path) -> None:
    h, directory, guard, _ = _naked(tmp_path)
    reject(h, guard, "Order would immediately trigger. (-2021)")
    assert _placed(h) == [(D("2"), _RECORDED), (D("2"), None)]
    exit_order = h.sent[1]
    assert exit_order.order_type is OrderType.MARKET and exit_order.is_reduce_only
    assert [g.order_type for g in _section(directory).guards] == ["MARKET"]
    _bar(h)
    assert len(h.sent) == 2, "the exit on its way covers what it takes"


def test_a_guard_through_the_market_already_leaves_at_the_market(tmp_path) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    close(stop)
    h.bars = [NS(close=D("70"), ts_event=0)]
    _restart(h, directory)
    assert _placed(h) == [(D("2"), None)]


def test_a_guard_partly_filled_covers_what_is_left(tmp_path) -> None:
    h, directory, guard, _ = _naked(tmp_path)
    accept(h, guard)
    fill(h, guard, "0.5", position_left="1.5", price="80")
    _bar(h)
    assert h.sent == [guard]
    (record,) = _section(directory).guards
    assert (record.quantity, record.leaves) == (D("2.000"), D("1.500"))


def test_a_stop_cancelled_by_hand_is_missed_on_the_next_bar_not_at_once(tmp_path) -> None:
    h, _directory, stop, _ = _quarantined(tmp_path)
    (guard,) = h.sent
    cancel_confirmed(h, stop)
    assert h.sent == [guard]
    _bar(h)
    # The guard gives no price, and the position-wide stop is gone: the file has it.
    assert _placed(h)[1:] == [(D("2"), _RECORDED)]


def test_a_guard_goes_out_though_it_cannot_be_written(tmp_path) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    close(stop)

    reasons = _restart(h, directory, writer=_no_space)
    assert _placed(h) == [(D("2"), _RECORDED)]
    assert reasons.active() == frozenset(
        {_QUARANTINED, (BlockReason.PERSISTENCE_UNAVAILABLE, None)}
    )
    _working_writes(h)
    _bar(h)
    assert [g.order_id for g in _section(directory).guards] == [str(h.sent[0].client_order_id)]
    assert reasons.active() == frozenset({_QUARANTINED})


def test_two_guards_never_share_an_id_with_what_was_written_ahead(tmp_path) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    ahead = _next_id(stop, step=40_000)
    close(stop)
    _edit(directory, lambda s: replace(s, intents=(_record(stop, order_id=ahead),)))
    _restart(h, directory)
    guard = parse_slot_order_id(str(h.sent[0].client_order_id))
    written = parse_slot_order_id(ahead)
    assert guard is not None and written is not None
    assert guard.cycle == written.cycle and guard.sequence > written.sequence


def test_a_guard_that_cannot_be_built_does_not_stop_the_start(tmp_path) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    close(stop)

    def broken(harness: Harness) -> None:
        def submit(_order: NS) -> None:
            raise RuntimeError("the venue client failed")

        harness.submit_order = submit

    reasons = _restart(h, directory, also=broken)
    assert _QUARANTINED in reasons.active()
    assert _section(directory).state == "quarantined"


def _fails_half_way(h: Harness, held: str) -> None:
    """An entry whose event fails after the fill was counted and before it was covered."""
    h.position.quantity = D(held)
    h.positions = [h.position]
    with pytest.raises(RuntimeError), h._checkpoint.event():
        h.ctx.protective_slots.track_fill(is_long=True, quantity_after=D(held), price=D("100"))
        raise RuntimeError("half way")


def test_a_running_instrument_is_guarded_in_the_event_that_quarantined_it(tmp_path) -> None:
    h, directory, _stop = _long_of_two(tmp_path)
    committed = _section(directory)
    _fails_half_way(h, "3")
    (guard,) = h.sent[1:]
    assert (guard.quantity.as_decimal(), guard.trigger_price.as_decimal()) == (D("1"), D("90"))
    section = _section(directory)
    assert section.state == "quarantined"
    assert (section.position, section.orders) == (committed.position, committed.orders)
    assert [g.order_id for g in section.guards] == [str(guard.client_order_id)]
    _bar(h)
    assert len(h.sent) == 2


def test_a_guard_that_fails_to_go_out_is_committed_as_quarantined_and_tried_on_a_bar(
    tmp_path,
) -> None:
    h, directory, _stop = _long_of_two(tmp_path)
    original = h._protective_stops._send

    def broken(*_args, **_kwargs) -> None:
        raise ValueError("no order could be built")

    h._protective_stops._send = broken
    _fails_half_way(h, "3")
    assert _section(directory).state == "quarantined"
    h._protective_stops._send = original
    _bar(h)
    assert _placed(h)[1:] == [(D("1"), D("90.00"))]


# ---- a quarantined position goes on -------------------------------------------------------------------


def _fill_event(h: Harness, order_id: str, quantity: str, side: OrderSide, price: str) -> NS:
    return NS(
        instrument_id=h.instrument.id,
        client_order_id=ClientOrderId(order_id),
        last_qty=D(quantity),
        last_px=Price.from_str(price),
        order_side=side,
        ts_event=h.now_ns,
    )


def _unexplained(
    h: Harness, quantity: str, side: OrderSide, *, held: str, price: str = "100"
) -> None:
    """A fill of an order no tag or tracker says anything about; ``held`` is signed."""
    signed = D(held)
    h.position.quantity = abs(signed)
    h.position.is_long = signed > 0
    h.positions = [h.position] if signed else []
    with h._checkpoint.event():
        h._protective_stops.on_fill(h.ctx, _fill_event(h, "E-left", quantity, side, price))


def test_a_second_restart_guards_what_has_gone_missing_since(tmp_path) -> None:
    h, directory, _stop, _ = _quarantined(tmp_path)
    reason = _section(directory).quarantine_reason
    h.position.quantity = D("4")
    _restart(h, directory)
    assert _placed(h) == [(D("1"), D("90.00"))]
    section = _section(directory)
    assert section.quarantine_reason == reason and len(section.guards) == 2


def test_a_stop_found_at_the_start_and_refused_is_no_failed_close(tmp_path) -> None:
    h, _directory, stop, reasons = _quarantined(tmp_path)
    reject(h, stop)
    assert h.cancelled == [] and h.ctx.order_tracker.close_reject_count == 0
    assert reasons.active() == frozenset({_QUARANTINED})
    h.now_ns += 31 * _SECOND
    _bar(h)
    assert _placed(h)[1:] == [(D("2"), _RECORDED)]


def test_what_is_found_resting_is_numbered_above_whoever_it_was(tmp_path) -> None:
    """Ids carry no instrument, so the next cycle of any one is above it."""
    h, directory, stop = _long_of_two(tmp_path)
    (directory / CHECKPOINT_NAME).unlink()
    _gone(h)
    _restart(h, directory)
    old = parse_slot_order_id(str(stop.client_order_id))
    assert old is not None and h._protective_stops.cycle_floor == old.cycle


def test_what_is_added_to_a_quarantined_position_is_guarded_at_once(tmp_path) -> None:
    h, directory, stop, _ = _quarantined(tmp_path)
    asked: list = []
    h.protective_stop_price = lambda *args: asked.append(args)
    frozen = _section(directory)
    _unexplained(h, "1", OrderSide.BUY, held="4", price="105")
    assert _placed(h) == [(D("1"), D("90.00"))] * 2
    # The strategy's own entry arrives the same way and is guarded the same way.
    _enter(h, "1", held="5", price="105")
    assert _placed(h) == [(D("1"), D("90.00"))] * 3
    after = _section(directory)
    assert (after.position, after.slots, after.orders) == (
        frozen.position,
        frozen.slots,
        frozen.orders,
    )
    assert h.cancelled == [] and stop.is_open
    assert asked == [], "the strategy is not asked for a price"


def test_a_quarantined_position_turned_over_is_guarded_on_its_new_side(tmp_path) -> None:
    h, _directory, _stop, reasons = _quarantined(tmp_path)
    h.position.avg_px_open = 90.0
    _unexplained(h, "4", OrderSide.SELL, held="-1", price="90")
    guard = h.sent[-1]
    assert guard.side is OrderSide.BUY
    assert (guard.quantity.as_decimal(), guard.trigger_price.as_decimal()) == (
        D("1"),
        D("107.99"),
    )
    # The report that the old side closed: a position is open, so nothing ends.
    h._protective_stops.on_position_closed(h.ctx)
    assert h.cancelled == [] and _QUARANTINED in reasons.active()


def test_a_quarantine_ends_once_the_venue_closed_the_position_and_its_stops_are_gone(
    tmp_path,
) -> None:
    h, directory, stop, reasons = _quarantined(tmp_path)
    (guard,) = h.sent
    foreign = _venue_order(h, "manual-1", "1")
    late = _venue_order(h, _next_id(stop, step=900), "1")  # its own, and nothing knew it
    _gone(h)
    assert h._protective_stops.on_position_closed(h.ctx) == 3
    assert set(h.cancelled) == {stop.client_order_id, guard.client_order_id, late.client_order_id}
    assert foreign.is_open and not foreign.is_pending_cancel
    assert _QUARANTINED in reasons.active(), "the cancels are not answered yet"
    cancel_confirmed(h, stop)
    cancel_confirmed(h, guard)
    assert _section(directory).state == "quarantined"
    cancel_confirmed(h, late)
    assert _section(directory).state == "quarantined", "the one placed by hand still rests"
    close(foreign)
    _bar(h)
    assert not reasons
    assert _section(directory).state == "flat"
    _enter(h, "1", held="1")
    assert _placed(h)[-1] == (D("1"), D("90.00"))
    taken = parse_slot_order_id(str(h.sent[-1].client_order_id))
    old = parse_slot_order_id(str(late.client_order_id))
    assert taken is not None and old is not None and taken.cycle > old.cycle


def test_a_cancel_after_the_close_that_got_lost_is_sent_again_on_a_bar(tmp_path) -> None:
    h, _directory, stop, reasons = _quarantined(tmp_path)
    (guard,) = h.sent
    _gone(h)
    h._protective_stops.on_position_closed(h.ctx)
    cancel_confirmed(h, guard)
    stop.is_pending_cancel = False
    _bar(h)
    assert h.cancelled.count(stop.client_order_id) == 2
    close(stop)  # done at the venue, and no word of it reached the strategy
    _bar(h)
    assert not reasons


def test_a_position_opened_before_the_last_stop_is_gone_keeps_the_quarantine(tmp_path) -> None:
    h, _directory, stop, reasons = _quarantined(tmp_path)
    (guard,) = h.sent
    _gone(h)
    h._protective_stops.on_position_closed(h.ctx)
    sent = len(h.sent)
    _unexplained(h, "1", OrderSide.BUY, held="1", price="50")
    cancel_confirmed(h, stop)
    cancel_confirmed(h, guard)
    assert _QUARANTINED in reasons.active()
    assert len(h.sent) == sent + 1, "it is guarded: the stops being cancelled do not count"
    _bar(h)
    assert len(h.sent) == sent + 1


def test_a_position_opened_and_not_yet_guarded_keeps_the_quarantine_too(tmp_path) -> None:
    h, _directory, stop, reasons = _quarantined(tmp_path)
    (guard,) = h.sent
    _gone(h)
    h._protective_stops.on_position_closed(h.ctx)
    _unexplained(h, "1", OrderSide.BUY, held="1", price="50")
    reject(h, h.sent[-1])
    cancel_confirmed(h, stop)
    cancel_confirmed(h, guard)
    assert _QUARANTINED in reasons.active()


# ---- a run that keeps no checkpoint --------------------------------------------------------------------


@pytest.mark.parametrize("environment", ["testnet", "live", None])
@pytest.mark.parametrize("stop_rests", [True, False])
def test_without_a_directory_a_position_found_is_quarantined_and_guarded(
    tmp_path, environment, stop_rests
) -> None:
    h, _directory, stop = _long_of_two(tmp_path)
    if not stop_rests:
        close(stop)
    h.run_declaration = None if environment is None else RunDeclaration.of(environment)
    reasons = _restart(h, None)
    assert reasons.active() == frozenset({_QUARANTINED})
    assert _placed(h) == ([] if stop_rests else [(D("2"), _EMERGENCY)])
    sent = list(h.sent)
    _bar(h)
    h.clock.advance(60 * _SECOND)
    assert h.sent == sent and h.cancelled == []
    for order in sent:
        accept(h, order)
    _gone(h)
    h._protective_stops.on_position_closed(h.ctx)
    for order in list(h.orders.values()):
        cancel_confirmed(h, order)
    assert not reasons


def test_without_a_directory_a_stop_left_behind_is_enough(tmp_path) -> None:
    h, _directory, stop = _long_of_two(tmp_path)
    h.run_declaration = RunDeclaration(RunEnvironment.TESTNET)
    _gone(h)
    assert _restart(h, None).active() == frozenset({_QUARANTINED})
    assert h.cancelled == [] and h.sent == []
    close(stop)
    assert not _restart(h, None), "nothing is there and nothing is kept"


@pytest.mark.parametrize("known_as", ["retired", "superseded", "live"])
def test_without_a_directory_what_the_slots_know_is_going_does_not_count(
    tmp_path, known_as
) -> None:
    h, _directory, stop = _long_of_two(tmp_path)
    h._checkpoint.close()
    slots = h.ctx.protective_slots
    if known_as == "retired":
        slots.retire_order(stop.client_order_id)
    elif known_as == "superseded":
        slots.superseded.add(stop.client_order_id)
    sent = len(h.sent)
    _unexplained(h, "1", OrderSide.BUY, held="4", price="100")
    assert _placed(h)[sent:] == (
        [(D("2"), D("90.00"))] if known_as == "live" else [(D("4"), _EMERGENCY)]
    )


@pytest.mark.parametrize("environment", ["backtest", "sandbox"])
def test_a_backtest_or_sandbox_goes_by_the_ids_alone(tmp_path, environment) -> None:
    h, _directory, _stop = _long_of_two(tmp_path)
    h.position.quantity = D("3")  # what a checkpoint would have refused
    h.run_declaration = RunDeclaration.of(
        environment, use_reduce_only=True if environment == "backtest" else None
    )
    reasons = _restart(h, None)
    assert not reasons
    assert _placed(h) == [(D("1"), D("90.00"))], "the slot covers what was added"
    assert not h._checkpoint.is_quarantined(h.ctx)


@pytest.mark.parametrize("directory", [True, False])
def test_a_testnet_replaces_stops_only_with_a_directory(tmp_path, directory) -> None:
    h, path, _stop = _long_of_two(tmp_path, run=RunDeclaration(RunEnvironment.TESTNET))
    h.checkpoint_directory = path if directory else None
    decision = h._protective_stops.protect(h.ctx, D("95"))
    assert decision.action is (StopAction.REPLACE if directory else StopAction.REFUSED)


def test_live_does_not_replace_a_resting_stop_even_with_a_directory(tmp_path) -> None:
    h, path, stop = _long_of_two(tmp_path, run=RunDeclaration(RunEnvironment.LIVE))
    h.checkpoint_directory = path
    sent = len(h.sent)
    decision = h._protective_stops.protect(h.ctx, D("95"))
    assert decision.action is StopAction.REFUSED
    assert "run=live" in decision.reason
    assert len(h.sent) == sent and h.cancelled == []
    assert stop.trigger_price.as_decimal() == D("90.00"), "the stop stays where it was placed"


# ---- which instruments are walked ----------------------------------------------------------------------


def test_one_instrument_fails_closed_and_the_other_is_taken_back(tmp_path) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    other = _second_instrument(h)
    h.position.quantity = D("3")
    disk = _disk(directory)
    flat = SectionRecord(instrument_id="ETH-USDT.OKX", state="flat")
    (directory / CHECKPOINT_NAME).write_bytes(
        encode_checkpoint(replace(disk, sections=(*disk.sections, flat)))
    )
    reasons = _restart(h, directory, confirmed=True)
    assert reasons.active() == frozenset({_QUARANTINED})
    assert _section(directory).state == "quarantined"
    assert _section(directory, "ETH-USDT.OKX").state == "flat"
    assert not h._checkpoint.is_quarantined(other)
    assert stop.is_open


def test_an_instrument_only_the_checkpoint_knows_is_reported_and_kept(tmp_path) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    disk = _disk(directory)
    sol = _venue_order(h, _next_id(stop, step=7))
    sol.instrument_id = InstrumentId.from_str("SOL-USDT.OKX")
    kept = SectionRecord(
        instrument_id="SOL-USDT.OKX", state="open", orders=(_record(sol),), next_sequence=9
    )
    (directory / CHECKPOINT_NAME).write_bytes(
        encode_checkpoint(replace(disk, sections=(*disk.sections, kept)))
    )
    h._contexts[InstrumentId.from_str("ETH-USDT.OKX")] = _second_instrument(h)
    h.log.reset_mock()
    reasons = _restart(h, directory, confirmed=True)
    assert _disk(directory).section("SOL-USDT.OKX") == kept
    assert sol.is_open and h.cancelled == [] and h.sent == []
    assert not reasons
    assert any("SOL-USDT.OKX" in call.args[0] for call in h.log.error.call_args_list)


def test_own_stops_on_an_instrument_nobody_knows_pause_new_risk(tmp_path) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    _second_instrument(h)
    sol = _venue_order(h, _next_id(stop, step=7))
    sol.instrument_id = InstrumentId.from_str("SOL-USDT.OKX")
    reasons = _restart(h, directory, confirmed=True)
    assert reasons.active() == frozenset({(BlockReason.QUARANTINED, "SOL-USDT.OKX")})
    assert sol.is_open and h.cancelled == [] and h.sent == []


def test_nothing_is_committed_before_the_file_was_judged(tmp_path) -> None:
    """What runs before the recovery, a strategy's own start among it, is an event with
    empty slots: committed, it would leave nothing to judge by."""
    h, directory, _stop = _long_of_two(tmp_path)
    before = (directory / CHECKPOINT_NAME).read_bytes()
    h._checkpoint.close()
    h.ctx.protective_slots = ProtectiveSlots()
    h._checkpoint = CheckpointKeeper(h)
    h._protective_stops = ProtectiveStopCoordinator(h)
    h._checkpoint.open(directory)
    with h._checkpoint.event():
        h._protective_stops.protect(h.ctx, D("95"))
    with pytest.raises(RuntimeError), h._checkpoint.event():
        raise RuntimeError("an indicator could not be built")
    assert (directory / CHECKPOINT_NAME).read_bytes() == before


def test_the_file_descriptors_of_a_restart_are_the_first_ones_again(tmp_path) -> None:
    h, directory, _stop = _long_of_two(tmp_path)
    before = len(os.listdir("/dev/fd"))
    _restart(h, directory)
    assert len(os.listdir("/dev/fd")) == before


# ---- fills nothing explains ----------------------------------------------------------------------------


def _taken_back(tmp_path: Path) -> tuple[Harness, Path, NS, BlockReasons]:
    h, directory, stop = _long_of_two(tmp_path)
    reasons = _restart(h, directory)
    assert not reasons
    return h, directory, stop, reasons


def test_what_an_entry_left_resting_adds_is_the_position_wide_slots(tmp_path) -> None:
    h, directory, _stop, reasons = _taken_back(tmp_path)
    _unexplained(h, "1", OrderSide.BUY, held="3", price="94")
    position = h.ctx.protective_slots.position
    assert (position.entry_quantity, position.entry_average) == (D("3"), D("98"))
    h.clock.fire("protective-cover-")
    assert _placed(h) == [(D("1"), D("90.00"))]
    written = _section(directory).position
    assert written is not None and written.average == D("98")
    assert not reasons


def test_an_entry_left_resting_that_opens_the_position_gives_it_its_first_stop(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    assert not _restart(h, directory, confirmed=True)
    _unexplained(h, "1", OrderSide.BUY, held="1", price="100")
    assert _placed(h) == [(D("1"), D("90.00"))]


def test_a_holding_too_small_to_sell_is_no_position_and_a_fill_on_top_of_it_is(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    h.position.quantity = D("0.0004")
    h.positions = [h.position]
    assert not _restart(h, directory, confirmed=True)
    assert _section(directory).state == "flat" and h.sent == []
    _unexplained(h, "1", OrderSide.BUY, held="1.0004", price="100")
    assert _placed(h) == [(D("1"), D("90.00"))]
    assert not h._checkpoint.is_quarantined(h.ctx), "it adds up with what was there"


def test_the_entry_the_strategy_waits_for_is_not_taken_for_an_unexplained_one(tmp_path) -> None:
    h, _directory, _ = _opened(tmp_path, prices={"addon": D("104")})
    _enter(h, "2", held="2")
    accept(h, stops(h)[0])
    _enter(h, "1", held="3", slot="addon", price="110")
    position = h.ctx.protective_slots.position
    assert position.entry_quantity == D("2") and position.entry_average == D("100")


@pytest.mark.parametrize("held", ["1", "0"])
def test_a_fill_that_reduces_or_closes_takes_the_ways_there_are(tmp_path, held) -> None:
    h, _directory, stop, reasons = _taken_back(tmp_path)
    _unexplained(h, "1" if held == "1" else "2", OrderSide.SELL, held=held, price="100")
    assert h.sent == [] and h.cancelled == []
    if held == "0":
        h._protective_stops.on_position_closed(h.ctx)
        assert h.cancelled == [stop.client_order_id]
    else:
        assert h.ctx.protective_slots.position.entry_quantity == D("1")
    assert not reasons


def test_a_fill_through_zero_closes_the_old_slots_and_protects_the_new_side(tmp_path) -> None:
    h, directory, stop, reasons = _taken_back(tmp_path)
    old = parse_slot_order_id(str(stop.client_order_id))
    h._protective_stops._strategy.protective_stop_price = lambda *_a: None
    _unexplained(h, "3", OrderSide.SELL, held="-1", price="95")
    assert h.cancelled == [stop.client_order_id]
    (new,) = h.sent
    assert (new.quantity.as_decimal(), new.side) == (D("1"), OrderSide.BUY)
    assert new.trigger_price.as_decimal() == D("114.00"), "95 and 20 percent"
    taken = parse_slot_order_id(str(new.client_order_id))
    assert taken is not None and old is not None and taken.cycle > old.cycle
    # The report that the long closed comes after: it is not about the short's stop.
    accept(h, new)
    assert h._protective_stops.on_position_closed(h.ctx) == 0
    assert not h.ctx.protective_slots.close_settled, "that was the one report it was for"
    assert h.cancelled == [stop.client_order_id]
    assert h.ctx.protective_slots.position.entry_quantity == D("1")
    section = _section(directory)
    assert section.position is not None
    assert (section.position.side, section.position.quantity, section.position.average) == (
        "SHORT",
        D("1"),
        D("95.00"),
    )
    assert not reasons
    # The short's own close is.
    _gone(h)
    assert h._protective_stops.on_position_closed(h.ctx) == 1
    assert h.cancelled == [stop.client_order_id, new.client_order_id]


def test_a_fill_that_does_not_add_up_fails_closed_and_is_guarded(tmp_path) -> None:
    h, directory, _stop, _reasons = _taken_back(tmp_path)
    reasons = _with_reasons(h)
    _unexplained(h, "1", OrderSide.BUY, held="4", price="100")
    section = _section(directory)
    assert section.state == "quarantined" and "does not add up" in (section.quarantine_reason or "")
    assert reasons.active() == frozenset({_QUARANTINED})
    assert _placed(h) == [(D("2"), D("90.00"))]
    _bar(h)
    assert len(h.sent) == 1
