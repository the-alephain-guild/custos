"""The slot checkpoint kept in step with the slots: when it is written, what is written
ahead of an order or a cancel, what a failed write lets through, and what an event
that fails half way leaves on disk.

The harness is the in-memory strategy of the other slot tests, with the checkpoint
opened on a private directory. "A crash at a point" is read as what the file holds at
that point: nothing after it is written.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from contextlib import suppress
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from custos_toolkit.signals.types import Signal, SignalDirection
from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler, TradeEventHandler
from custos_toolkit_nautilus.adapter.pair_context import PairContext
from custos_toolkit_nautilus.adapter.protective_checkpoint import (
    CHECKPOINT_NAME,
    Checkpoint,
    CheckpointLock,
    SectionRecord,
    decode_checkpoint,
    encode_checkpoint,
)
from custos_toolkit_nautilus.adapter.protective_order_ids import (
    owner_token,
    parse_slot_order_id,
)
from custos_toolkit_nautilus.adapter.protective_slots import (
    POSITION_SLOT,
    GuardSent,
    ProtectiveSlots,
    StopAction,
)
from custos_toolkit_nautilus.adapter.strategy_core import BlockReason, BlockReasons
from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy
from nautilus_trader.model import ClientOrderId, InstrumentId, OrderSide, OrderType, Price

from tests.toolkit._protective_harness import (
    REGISTERED_RUN,
    accept,
    cancel_confirmed,
    cancel_refused,
    fill_entry,
    reject,
    slot_harness,
    stops,
)
from tests.toolkit._strategy_harness import Harness

_SECOND = 1_000_000_000
_KEY = "BTC-USDT.OKX"


def _directory(tmp_path: Path) -> Path:
    directory = tmp_path.resolve() / "checkpoint"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    return directory


def _with_reasons(h: Harness) -> BlockReasons:
    """Give the harness the strategy's real pause bookkeeping."""
    reasons = BlockReasons()
    h.pause = reasons.add  # type: ignore[method-assign]
    h.lift_block = reasons.discard  # type: ignore[method-assign]
    return reasons


def _recover(h: Harness) -> None:
    """The start's recovery, as the strategy runs it inside one event."""
    OrderReconciler(h).recover_from_existing_positions()
    h._checkpoint.after_recovery()


def _opened(
    tmp_path: Path, *, run=None, prices: dict[str, Decimal] | None = None
) -> tuple[Harness, Path, BlockReasons]:
    """A flat start with the checkpoint open; the start's checkpoint is written."""
    h = slot_harness(prices, run=run)
    reasons = _with_reasons(h)
    h.positions = []
    h.position.quantity = Decimal("0")
    directory = _directory(tmp_path)
    h._checkpoint.open(directory)
    with h._checkpoint.event():
        _recover(h)
    return h, directory, reasons


def _disk(directory: Path, strategy_id: str = "Harness-000") -> Checkpoint:
    data = (directory / CHECKPOINT_NAME).read_bytes()
    return decode_checkpoint(data, strategy_id=strategy_id, owner=owner_token(strategy_id))


def _section(directory: Path, key: str = _KEY) -> SectionRecord:
    section = _disk(directory).section(key)
    assert section is not None
    return section


def _enter(
    h: Harness, quantity: str, *, price: str = "100", slot: str | None = None, held: str
) -> None:
    """An entry fill as the engine reports it: the fill, then the entry it was for."""
    entry_id = ClientOrderId(f"E-{len(h.sent)}-{held}")
    h.ctx.order_tracker.set_entry_order(entry_id, side=1)
    with h._checkpoint.event():
        h.position.quantity = Decimal(held)
        h.positions = [h.position]
        h._protective_stops.on_fill(
            h.ctx,
            NS(
                client_order_id=entry_id,
                last_qty=Decimal(quantity),
                last_px=Price.from_str(price),
                order_side=OrderSide.BUY,
                ts_event=h.now_ns,
            ),
        )
        fill_entry(h, quantity, slot=slot, price=price)


def _failing_writes(h: Harness) -> list[bytes]:
    """Every write from now on fails; returns what was attempted."""
    attempted: list[bytes] = []

    def full(_directory: Path, data: bytes) -> None:
        attempted.append(data)
        raise OSError(28, "No space left on device")

    h._checkpoint.writer = full
    return attempted


def _working_writes(h: Harness) -> None:
    from custos_toolkit_nautilus.adapter.protective_checkpoint import write_checkpoint_file

    h._checkpoint.writer = write_checkpoint_file


def _writes_in_turn(h: Harness, *outcomes: bool) -> None:
    """The next writes succeed or fail in this order; every one after them succeeds."""
    from custos_toolkit_nautilus.adapter.protective_checkpoint import write_checkpoint_file

    left = list(outcomes)

    def writer(directory: Path, data: bytes) -> None:
        if left and not left.pop(0):
            raise OSError(28, "No space left on device")
        write_checkpoint_file(directory, data)

    h._checkpoint.writer = writer


def _on_send(h: Harness, action: Callable[[NS], None]) -> None:
    """Run ``action`` with each order the moment it is submitted."""
    original = h.submit_order

    def submit(order: NS) -> None:
        action(order)
        original(order)

    h.submit_order = submit  # type: ignore[method-assign]


# ---- the start ----------------------------------------------------------------------


def test_the_start_writes_a_checkpoint_for_every_configured_instrument(tmp_path) -> None:
    _h, directory, reasons = _opened(tmp_path)
    disk = _disk(directory)
    assert [s.instrument_id for s in disk.sections] == [_KEY]
    assert disk.sections[0].state == "flat"
    assert disk.write_sequence == 1
    assert not reasons


def test_without_a_directory_nothing_is_written_and_every_order_goes_out(tmp_path) -> None:
    h = slot_harness()
    assert not h._checkpoint.active
    fill_entry(h, "1")
    assert len(stops(h)) == 1
    assert list(tmp_path.iterdir()) == []


# ---- the position's cost through the checkpoint --------------------------------------


def test_the_cost_written_is_the_toolkits_own_and_carries_on_exactly(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    h.position.avg_px_open = 555.5  # the engine's float is never what is written
    _enter(h, "1", price="100.10", held="1")
    _enter(h, "2", price="100.20", held="3")
    first = (Decimal("100.10") + Decimal("100.20") * 2) / 3
    position = _section(directory).position
    assert position is not None and position.average == first and position.quantity == 3
    # What a restart does with it: the cost read back is weighted on.
    slots = ProtectiveSlots()
    slots.restore_held(is_long=True, quantity=position.quantity, average=position.average)
    slots.track_fill(is_long=True, quantity_after=Decimal("4"), price=Decimal("100.30"))
    assert slots.held_average == (first * 3 + Decimal("100.30")) / 4


# ---- commits at the outermost boundary ----------------------------------------------


def test_nothing_is_committed_until_the_outermost_event_ends(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    with h._checkpoint.event():
        _enter(h, "1", held="1")
        inside = _section(directory)
        assert inside.position is None, "an inner event does not commit"
        assert [i.order_id for i in inside.intents] == [str(stops(h)[0].client_order_id)]
    after = _section(directory)
    assert after.position is not None and after.intents == ()
    assert [o.order_id for o in after.orders] == [str(stops(h)[0].client_order_id)]


def test_an_event_that_changes_nothing_writes_nothing(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    before = (directory / CHECKPOINT_NAME).read_bytes()
    with h._checkpoint.event():
        pass
    assert (directory / CHECKPOINT_NAME).read_bytes() == before


def test_the_settling_timer_commits_the_stop_it_places(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    _enter(h, "1", held="1")
    accept(h, stops(h)[0])
    _enter(h, "1", held="2")
    assert len(stops(h)) == 1, "the add is covered once the fill has settled"
    h.clock.fire("protective-cover-")
    (_, delta) = stops(h)
    assert str(delta.client_order_id) in {o.order_id for o in _section(directory).orders}


def test_the_replacement_timeout_commits_the_abandoned_stop(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path, run=REGISTERED_RUN)
    _enter(h, "1", held="1")
    (old,) = stops(h)
    accept(h, old)
    with h._checkpoint.event():
        h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    assert _section(directory).replacements[0].incoming == str(new.client_order_id)
    h.clock.advance(31 * _SECOND)
    section = _section(directory)
    assert section.replacements == ()
    (record,) = [o for o in section.orders if o.order_id == str(new.client_order_id)]
    assert record.state == "retired" and record.cancel_requested


def test_the_cancel_retry_timer_commits_the_cancel_it_sends_again(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path, run=REGISTERED_RUN)
    _enter(h, "1", held="1")
    (old,) = stops(h)
    accept(h, old)
    with h._checkpoint.event():
        h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    accept(h, new)
    # The venue lost the cancel: the order rests again, not pending a cancel.
    old.is_pending_cancel = False
    old.leaves_qty = h.instrument.make_qty(Decimal("0.4"))
    h.clock.advance(6 * _SECOND)
    assert h.cancelled.count(old.client_order_id) == 2
    (record,) = [o for o in _section(directory).orders if o.order_id == str(old.client_order_id)]
    assert record.cancel_requested and record.state == "superseded"
    assert record.leaves == Decimal("0.400"), "the timer's event is committed"


def test_a_venue_resizing_a_stop_is_committed(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    accept(h, stop)
    stop.quantity = h.instrument.make_qty(Decimal("0.5"))
    stop.leaves_qty = stop.quantity
    h._protective_stops.on_updated(
        h.ctx, NS(client_order_id=stop.client_order_id, quantity=stop.quantity)
    )
    (record,) = _section(directory).orders
    assert record.quantity == Decimal("0.500") and record.leaves == Decimal("0.500")


# ---- writing ahead ------------------------------------------------------------------


def test_an_order_is_on_disk_before_it_is_sent(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    seen: list[SectionRecord] = []
    _on_send(h, lambda _order: seen.append(_section(directory)))
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    (at_send,) = seen
    (intent,) = at_send.intents
    assert intent.order_id == str(stop.client_order_id)
    assert (intent.side, intent.order_type, intent.trigger_price) == (
        "SELL",
        "STOP_MARKET",
        Decimal("90.00"),
    )
    assert intent.quantity == Decimal("1.000") and intent.leaves == Decimal("1.000")
    assert at_send.cycle == h.ctx.protective_slots.cycle
    assert at_send.next_sequence == h.ctx.protective_slots.next_sequence
    assert at_send.position is None, "the rest of the event is not written ahead"


def test_a_second_order_of_one_event_is_written_with_the_first(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path, prices={"addon": Decimal("104")})
    seen: list[SectionRecord] = []
    _on_send(h, lambda _order: seen.append(_section(directory)))
    with h._checkpoint.event():
        _enter(h, "1", held="1")
        _enter(h, "0.5", slot="addon", price="110", held="1.5")
    first, second = seen
    assert len(first.intents) == 1
    assert [i.slot for i in second.intents] == [POSITION_SLOT, "addon"]


def test_a_stop_refused_inside_submit_is_still_on_disk_until_the_commit(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    h.submit_order = lambda _order: False  # type: ignore[method-assign]
    with h._checkpoint.event():
        _enter(h, "1", held="1")
        assert len(_section(directory).intents) == 1
    assert _section(directory).intents == ()
    assert _section(directory).orders == ()


def test_a_replacing_stop_is_written_with_its_replacement(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path, run=REGISTERED_RUN)
    _enter(h, "1", held="1")
    (old,) = stops(h)
    accept(h, old)
    seen: list[SectionRecord] = []
    _on_send(h, lambda _order: seen.append(_section(directory)))
    with h._checkpoint.event():
        h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    (at_send,) = seen
    (replacement,) = at_send.replacements
    assert replacement.incoming == str(new.client_order_id)
    assert replacement.retiring == (str(old.client_order_id),)
    assert not replacement.accepted and not replacement.abandoned
    assert [i.order_id for i in at_send.intents] == [str(new.client_order_id)]
    # Once the event is committed and before the venue answers, it is an order.
    after = _section(directory)
    assert after.intents == () and not after.replacements[0].accepted
    assert str(new.client_order_id) in {o.order_id for o in after.orders}


def test_a_cancel_is_on_disk_before_it_is_sent(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path, run=REGISTERED_RUN)
    _enter(h, "1", held="1")
    (old,) = stops(h)
    accept(h, old)
    with h._checkpoint.event():
        h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    seen: list[SectionRecord] = []
    original = h.cancel_order

    def cancel(order: NS) -> None:
        seen.append(_section(directory))
        original(order)

    h.cancel_order = cancel  # type: ignore[method-assign]
    accept(h, new)
    (at_cancel,) = seen
    (record,) = [o for o in at_cancel.orders if o.order_id == str(old.client_order_id)]
    assert record.cancel_requested
    # The acceptance itself is not written ahead: the replacement still reads as not
    # accepted, and the new stop is an order of the slot.
    assert not at_cancel.replacements[0].accepted
    cancel_confirmed(h, old)
    assert _section(directory).replacements == ()


def test_a_timed_out_replacement_is_on_disk_as_abandoned_before_its_cancel(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path, run=REGISTERED_RUN)
    _enter(h, "1", held="1")
    (old,) = stops(h)
    accept(h, old)
    with h._checkpoint.event():
        h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    seen: list[SectionRecord] = []
    original = h.cancel_order

    def cancel(order: NS) -> None:
        seen.append(_section(directory))
        original(order)

    h.cancel_order = cancel  # type: ignore[method-assign]
    h.clock.advance(31 * _SECOND)
    (at_cancel,) = seen
    (replacement,) = at_cancel.replacements
    assert replacement.abandoned
    (record,) = [o for o in at_cancel.orders if o.order_id == str(new.client_order_id)]
    assert record.cancel_requested
    assert h.cancelled == [new.client_order_id], "the old stop is not cancelled"


def test_closing_the_position_writes_each_cancel_ahead(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path, prices={"addon": Decimal("104")})
    _enter(h, "1", held="1")
    _enter(h, "0.5", slot="addon", price="110", held="1.5")
    for order in stops(h):
        accept(h, order)
    seen: list[set[str]] = []
    original = h.cancel_order

    def cancel(order: NS) -> None:
        marked = {o.order_id for o in _section(directory).orders if o.cancel_requested}
        seen.append(marked)
        assert str(order.client_order_id) in marked
        original(order)

    h.cancel_order = cancel  # type: ignore[method-assign]
    with h._checkpoint.event():
        h.positions = []
        h._protective_stops.on_position_closed(h.ctx)
    assert len(seen) == 2


def test_a_slot_order_cancelled_from_outside_the_slots_is_written_ahead_too(tmp_path) -> None:
    """The stale sweep, a shutdown that keeps protection, the runner by id: every cancel
    the strategy sends goes through one gate."""
    h, directory, _ = _opened(tmp_path)
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    accept(h, stop)
    entry = h.order(
        OrderType.LIMIT,
        client_order_id=ClientOrderId("ENTRY-9"),
        quantity=h.instrument.make_qty(Decimal("1")),
        order_side=OrderSide.BUY,
    )
    entry.instrument_id = h.instrument.id
    stop.instrument_id = h.instrument.id
    with h._checkpoint.event():
        assert NautilusTradingStrategy._cancel_allowed(h, entry.client_order_id)
        _failing_writes(h)
        assert not NautilusTradingStrategy._cancel_allowed(h, stop.client_order_id)
        _working_writes(h)
        assert NautilusTradingStrategy._cancel_allowed(h, stop.client_order_id)
        marked = {o.order_id for o in _section(directory).orders if o.cancel_requested}
        assert marked == {str(stop.client_order_id)}


def test_a_write_that_fails_several_times_leaves_the_last_good_file(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    _enter(h, "1", held="1")
    good = (directory / CHECKPOINT_NAME).read_bytes()
    _failing_writes(h)
    _enter(h, "1", held="2")
    h.clock.fire("protective-cover-")
    h.now_ns += 40 * _SECOND
    with h._checkpoint.event():
        h._protective_stops.maintain(h.ctx)
    assert (directory / CHECKPOINT_NAME).read_bytes() == good


# ---- a write that fails --------------------------------------------------------------


def test_with_writes_failing_the_first_stop_still_goes_out(tmp_path) -> None:
    h, _directory_, reasons = _opened(tmp_path)
    _failing_writes(h)
    _enter(h, "1", held="1")
    assert len(stops(h)) == 1
    assert (BlockReason.PERSISTENCE_UNAVAILABLE, None) in reasons.active()


def test_with_writes_failing_a_replacing_stop_is_held_back(tmp_path) -> None:
    h, _directory_, _ = _opened(tmp_path, run=REGISTERED_RUN)
    _enter(h, "1", held="1")
    accept(h, stops(h)[0])
    _failing_writes(h)
    with h._checkpoint.event():
        decision = h._protective_stops.protect(h.ctx, Decimal("95"))
    assert len(stops(h)) == 1
    assert decision.price == Decimal("90.00")
    assert h.ctx.protective_slots.replacement(POSITION_SLOT) is None


def test_with_writes_failing_an_add_past_the_stop_is_covered_at_the_bound(tmp_path) -> None:
    h, _directory_, _ = _opened(tmp_path, run=REGISTERED_RUN)
    _enter(h, "1", held="1")
    (first,) = stops(h)
    accept(h, first)
    _failing_writes(h)
    h.position.avg_px_open = Decimal("125")
    _enter(h, "1", price="150", held="2")
    h.clock.fire("protective-cover-")
    _, delta = stops(h)
    assert (delta.quantity.as_decimal(), delta.trigger_price.as_decimal()) == (
        Decimal("1.000"),
        Decimal("100.00"),
    ), "the missing quantity at the bound, not a replacement of the whole slot"
    assert h.ctx.protective_slots.replacement(POSITION_SLOT) is None


def test_with_writes_failing_a_short_slot_is_repaired(tmp_path) -> None:
    h, _directory_, _ = _opened(tmp_path)
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    accept(h, stop)
    _failing_writes(h)
    reject(h, stop)
    h.now_ns += 31 * _SECOND
    with h._checkpoint.event():
        h._protective_stops.maintain(h.ctx)
    assert len(stops(h)) == 2, "the refused stop is placed again"


def test_with_writes_failing_no_slot_order_is_cancelled(tmp_path) -> None:
    """A replacing stop that timed out: its cancel waits for a write that succeeds."""
    h, directory, _ = _opened(tmp_path, run=REGISTERED_RUN)
    _enter(h, "1", held="1")
    (old,) = stops(h)
    accept(h, old)
    with h._checkpoint.event():
        h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    _failing_writes(h)
    h.clock.advance(31 * _SECOND)
    assert h.cancelled == []
    _working_writes(h)
    with h._checkpoint.event():
        h._protective_stops.maintain(h.ctx)
    assert h.cancelled == [new.client_order_id], "chased once a write succeeds"
    marked = {o.order_id: o.cancel_requested for o in _section(directory).orders}
    assert marked == {str(old.client_order_id): False, str(new.client_order_id): True}


def test_with_writes_failing_the_stops_of_a_position_the_venue_closed_are_cancelled(
    tmp_path,
) -> None:
    """Nothing is left for them to protect, and only the checkpoint is behind."""
    h, directory, _ = _opened(tmp_path)
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    accept(h, stop)
    _failing_writes(h)
    with h._checkpoint.event():
        h.positions = []
        h._protective_stops.on_position_closed(h.ctx)
    assert h.cancelled == [stop.client_order_id]
    _working_writes(h)
    with h._checkpoint.event():
        pass
    assert {o.order_id: o.cancel_requested for o in _section(directory).orders} == {
        str(stop.client_order_id): True
    }


@pytest.mark.parametrize(
    ("policy", "sent"), [("flatten", True), ("preserve", False), (None, False)]
)
def test_with_writes_failing_only_a_shutdown_that_flattens_cancels_a_slot_order(
    tmp_path, policy: str | None, sent: bool
) -> None:
    h, _directory_, _ = _opened(tmp_path)
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    accept(h, stop)
    stop.instrument_id = h.instrument.id
    _failing_writes(h)
    h._shutdown_position_policy = policy
    with h._checkpoint.event():
        assert NautilusTradingStrategy._cancel_allowed(h, stop.client_order_id) is sent


def test_a_cancel_of_all_writes_ahead_a_slot_order_still_on_its_way(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    _enter(h, "1", held="1")
    (stop,) = stops(h)  # sent, not yet accepted: in flight, not open
    stop.instrument_id = h.instrument.id
    h.cache.orders_inflight = lambda **_kw: [stop]
    with h._checkpoint.event():
        assert NautilusTradingStrategy._slot_cancels_written(
            h, h.instrument.id, None, None, True, None
        )
        section = _section(directory)
        (record,) = [
            r
            for r in (*section.orders, *section.intents)
            if r.order_id == str(stop.client_order_id)
        ]
        assert record.cancel_requested


def test_with_writes_failing_a_cancel_of_all_keeps_slot_orders_and_cancels_the_rest(
    tmp_path,
) -> None:
    h, _directory_, _ = _opened(tmp_path)
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    accept(h, stop)
    on_its_way, emulated = (
        h.order(
            OrderType.LIMIT,
            client_order_id=ClientOrderId(name),
            quantity=h.instrument.make_qty(Decimal("1")),
            order_side=OrderSide.BUY,
        )
        for name in ("ENTRY-1", "ENTRY-2")
    )
    h.cache.orders_inflight = lambda **_kw: [on_its_way]
    h.cache.orders_emulated = lambda **_kw: [emulated]
    _failing_writes(h)
    with h._checkpoint.event():
        assert not NautilusTradingStrategy._slot_cancels_written(
            h, h.instrument.id, None, None, True, None
        )
    assert sorted(map(str, h.cancelled)) == ["ENTRY-1", "ENTRY-2"]


def test_a_commit_in_place_but_not_synced_is_what_the_next_write_builds_on(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rename went through and the directory sync did not: the file holds the new
    version, so the next write starts from it and not from the one before."""
    h, directory, reasons = _opened(tmp_path)
    real_fsync = os.fsync

    def directory_sync_fails(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "Input/output error")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", directory_sync_fails)
    _enter(h, "1", held="1")
    (first,) = stops(h)
    assert (BlockReason.PERSISTENCE_UNAVAILABLE, None) in reasons.active()
    accept(h, first)
    seen: list[SectionRecord] = []
    _on_send(h, lambda _order: seen.append(_section(directory)))
    _enter(h, "1", held="2")
    h.clock.fire("protective-cover-")
    (at_send,) = seen
    # The fill's own event put the larger position in place before the timer sent.
    assert at_send.position is not None and at_send.position.quantity == Decimal("2")
    assert str(first.client_order_id) in {o.order_id for o in at_send.orders}
    assert (BlockReason.PERSISTENCE_UNAVAILABLE, None) in reasons.active()


def test_writes_reach_the_directory_opened_not_whatever_its_path_names_later(
    tmp_path,
) -> None:
    h, directory, _ = _opened(tmp_path)
    moved = directory.parent / "moved"
    os.rename(directory, moved)
    _directory(tmp_path)  # another directory where the first one was
    _enter(h, "1", held="1")
    assert not (directory / CHECKPOINT_NAME).exists()
    assert _section(moved).position is not None


def test_a_commit_that_succeeds_again_lifts_only_its_own_pause(tmp_path) -> None:
    h, _directory_, reasons = _opened(tmp_path)
    reasons.add(BlockReason.QUARANTINED, "ETH-USDT.OKX")
    _failing_writes(h)
    _enter(h, "1", held="1")
    assert (BlockReason.PERSISTENCE_UNAVAILABLE, None) in reasons.active()
    _working_writes(h)
    with h._checkpoint.event():
        h._protective_stops.maintain(h.ctx)
    assert reasons.active() == frozenset({(BlockReason.QUARANTINED, "ETH-USDT.OKX")})


def test_a_write_ahead_that_succeeds_does_not_lift_the_pause(tmp_path) -> None:
    from custos_toolkit_nautilus.adapter.protective_checkpoint import write_checkpoint_file

    h, _directory_, reasons = _opened(tmp_path)
    _enter(h, "1", held="1")
    accept(h, stops(h)[0])
    _failing_writes(h)
    _enter(h, "1", held="2")
    lifted: list[object] = []
    h.lift_block = lambda *args: lifted.append(args)  # type: ignore[method-assign]
    written: list[bytes] = []

    def only_ahead(directory: Path, data: bytes) -> None:
        # Writes ahead of an order succeed; the commit after it fails.
        if b'"intents": []' in data:
            raise OSError(28, "No space left on device")
        written.append(data)
        write_checkpoint_file(directory, data)

    h._checkpoint.writer = only_ahead
    h.clock.fire("protective-cover-")
    assert written, "the cover was written ahead"
    assert lifted == []
    assert (BlockReason.PERSISTENCE_UNAVAILABLE, None) in reasons.active()


def test_with_writes_still_failing_an_event_that_changes_nothing_keeps_the_pause(
    tmp_path,
) -> None:
    h, _directory_, reasons = _opened(tmp_path)
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    accept(h, stop)
    stop.instrument_id = h.instrument.id
    attempted = _failing_writes(h)
    with h._checkpoint.event():
        assert not NautilusTradingStrategy._cancel_allowed(h, stop.client_order_id)
    assert (BlockReason.PERSISTENCE_UNAVAILABLE, None) in reasons.active()
    tried = len(attempted)
    with h._checkpoint.event():
        pass
    assert (BlockReason.PERSISTENCE_UNAVAILABLE, None) in reasons.active()
    assert len(attempted) > tried, "the commit is tried again, not taken as done"
    _working_writes(h)
    with h._checkpoint.event():
        pass
    assert (BlockReason.PERSISTENCE_UNAVAILABLE, None) not in reasons.active()


def test_with_writes_failing_a_cancel_written_before_is_not_sent_again(tmp_path) -> None:
    h, _directory_, _ = _opened(tmp_path, run=REGISTERED_RUN)
    _enter(h, "1", held="1")
    (old,) = stops(h)
    accept(h, old)
    with h._checkpoint.event():
        h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    h.clock.advance(31 * _SECOND)
    assert h.cancelled == [new.client_order_id], "the timed-out stop's cancel is written and sent"
    cancel_refused(h, new)
    _failing_writes(h)
    h.now_ns += 40 * _SECOND
    with h._checkpoint.event():
        h._protective_stops.maintain(h.ctx)
    assert h.cancelled == [new.client_order_id], "not asked again while nothing can be written"
    _working_writes(h)
    with h._checkpoint.event():
        h._protective_stops.maintain(h.ctx)
    assert h.cancelled == [new.client_order_id, new.client_order_id]


def test_a_cancel_written_ahead_stays_on_disk_after_its_commit_failed(tmp_path) -> None:
    """The timeout's cancel and abandonment were written ahead, the commit after them
    failed, and the fill that follows commits nothing either: the next write ahead
    still says the replacing stop is being cancelled."""
    h, directory, _ = _opened(tmp_path, run=REGISTERED_RUN)
    _enter(h, "1", held="1")
    (old,) = stops(h)
    accept(h, old)
    with h._checkpoint.event():
        h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    _writes_in_turn(h, True, False, False)
    h.clock.advance(31 * _SECOND)
    assert h.cancelled == [new.client_order_id]
    _enter(h, "1", held="2")
    seen: list[SectionRecord] = []
    _on_send(h, lambda _order: seen.append(_section(directory)))
    h.clock.fire("protective-cover-")
    (at_send,) = seen
    (record,) = [o for o in at_send.orders if o.order_id == str(new.client_order_id)]
    assert record.cancel_requested
    (replacement,) = [r for r in at_send.replacements if r.incoming == str(new.client_order_id)]
    assert replacement.abandoned


def test_a_cancel_written_ahead_by_an_event_that_changed_nothing_else_stays(tmp_path) -> None:
    """The cancel was the event's only change, so its commit had nothing to add: the
    next write ahead still carries it."""
    h, directory, _ = _opened(tmp_path, prices={"addon": Decimal("104")})
    _enter(h, "1", held="1")
    _enter(h, "0.5", slot="addon", price="110", held="1.5")
    first, second = stops(h)
    for order in (first, second):
        accept(h, order)
        order.instrument_id = h.instrument.id
    with h._checkpoint.event():
        assert NautilusTradingStrategy._cancel_allowed(h, first.client_order_id)
    with h._checkpoint.event():
        assert NautilusTradingStrategy._cancel_allowed(h, second.client_order_id)
        marked = {o.order_id for o in _section(directory).orders if o.cancel_requested}
        assert marked == {str(first.client_order_id), str(second.client_order_id)}


def test_an_order_written_ahead_stays_on_disk_after_its_commit_failed(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    _writes_in_turn(h, True, False)
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    stop.instrument_id = h.instrument.id
    with h._checkpoint.event():
        assert NautilusTradingStrategy._cancel_allowed(h, stop.client_order_id)
        (record,) = [
            r
            for r in (*_section(directory).orders, *_section(directory).intents)
            if r.order_id == str(stop.client_order_id)
        ]
        assert record.cancel_requested


def _two_stops(h: Harness) -> tuple[NS, NS]:
    """A position whose own stop and whose part's stop both rest."""
    _enter(h, "1", held="1")
    _enter(h, "0.5", slot="addon", price="110", held="1.5")
    first, second = stops(h)
    for order in (first, second):
        accept(h, order)
        order.instrument_id = h.instrument.id
    return first, second


def _marked(directory: Path) -> set[str]:
    section = _section(directory)
    return {o.order_id for o in (*section.orders, *section.intents) if o.cancel_requested}


def test_a_cancel_held_back_is_not_written_as_asked(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path, prices={"addon": Decimal("104")})
    held, sent = _two_stops(h)
    with h._checkpoint.event():
        _writes_in_turn(h, False)
        assert not NautilusTradingStrategy._cancel_allowed(h, held.client_order_id)
        assert NautilusTradingStrategy._cancel_allowed(h, sent.client_order_id)
        assert _marked(directory) == {str(sent.client_order_id)}


def test_a_cancel_held_back_leaves_an_earlier_one_of_the_same_stop_written(tmp_path) -> None:
    """The first cancel went out and its commit failed; the second is held back. The
    file must go on saying that one was sent."""
    h, directory, _ = _opened(tmp_path, prices={"addon": Decimal("104")})
    first, second = _two_stops(h)
    _writes_in_turn(h, True, False, False)
    with h._checkpoint.event():
        assert NautilusTradingStrategy._cancel_allowed(h, first.client_order_id)
        h.ctx.protective_slots.take_sequence(h.now_ns // 1_000_000)  # something to commit
    with h._checkpoint.event():
        assert not NautilusTradingStrategy._cancel_allowed(h, first.client_order_id)
        assert NautilusTradingStrategy._cancel_allowed(h, second.client_order_id)
        assert _marked(directory) == {str(first.client_order_id), str(second.client_order_id)}


def test_a_timeout_whose_cancel_is_held_back_is_not_written_as_abandoned(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path, run=REGISTERED_RUN)
    _enter(h, "1", held="1")
    (old,) = stops(h)
    accept(h, old)
    with h._checkpoint.event():
        h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    old.instrument_id = h.instrument.id
    with h._checkpoint.event():
        _writes_in_turn(h, False)
        h.clock.advance(31 * _SECOND)
        assert h.cancelled == []
        assert NautilusTradingStrategy._cancel_allowed(h, old.client_order_id)
        (replacement,) = _section(directory).replacements
        assert replacement.incoming == str(new.client_order_id)
        assert not replacement.abandoned
        assert _marked(directory) == {str(old.client_order_id)}


def test_a_close_lets_out_the_cancels_it_names_and_nothing_once_it_is_over(tmp_path) -> None:
    h, _directory_, _ = _opened(tmp_path, prices={"addon": Decimal("104")})
    named, other = _two_stops(h)
    _failing_writes(h)
    keeper = h._checkpoint
    with h._checkpoint.event():
        with keeper.cancels_exempt(h.instrument.id, [named.client_order_id]):
            assert NautilusTradingStrategy._cancel_allowed(h, named.client_order_id)
            assert not NautilusTradingStrategy._cancel_allowed(h, other.client_order_id)
        with keeper.cancels_exempt(InstrumentId.from_str("ETH-USDT.OKX")):
            assert not NautilusTradingStrategy._cancel_allowed(h, named.client_order_id)
        with pytest.raises(RuntimeError), keeper.cancels_exempt(h.instrument.id):
            assert NautilusTradingStrategy._cancel_allowed(h, other.client_order_id)
            raise RuntimeError("the close failed")
        for order in (named, other):
            assert not NautilusTradingStrategy._cancel_allowed(h, order.client_order_id)


def test_the_cleanup_of_a_closed_position_exempts_only_the_stops_it_cancels(tmp_path) -> None:
    """A stop retired earlier is not one the cleanup cancels: a call back that cancels it
    meanwhile waits for a write."""
    h, _directory_, _ = _opened(tmp_path, prices={"addon": Decimal("104")})
    resting, retired = _two_stops(h)
    with h._checkpoint.event():
        h.ctx.protective_slots.retire_order(retired.client_order_id)
    _failing_writes(h)
    let_out: list[bool] = []
    original = h.cancel_order

    def cancel(order: NS) -> None:
        original(order)
        let_out.append(NautilusTradingStrategy._cancel_allowed(h, retired.client_order_id))

    h.cancel_order = cancel  # type: ignore[method-assign]
    h.positions = []
    h._protective_stops.on_position_closed(h.ctx)
    assert h.cancelled == [resting.client_order_id]
    assert let_out == [False]


def test_a_cancel_a_close_sent_unwritten_is_in_the_next_write(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path, prices={"addon": Decimal("104")})
    first, second = _two_stops(h)
    with h._checkpoint.event():
        _writes_in_turn(h, False)
        with h._checkpoint.cancels_exempt(h.instrument.id):
            assert NautilusTradingStrategy._cancel_allowed(h, first.client_order_id)
        assert _marked(directory) == set()
        assert NautilusTradingStrategy._cancel_allowed(h, second.client_order_id)
        assert _marked(directory) == {str(first.client_order_id), str(second.client_order_id)}


def test_a_written_cancel_that_never_reached_the_strategy_lets_no_later_one_out(tmp_path) -> None:
    h, _directory_, _ = _opened(tmp_path)
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    accept(h, stop)
    stop.instrument_id = h.instrument.id
    with h._checkpoint.event():
        # The harness's own cancel_order stands for one that does not get to the gate.
        h._protective_stops._cancel(h.ctx, stop.client_order_id)
        assert h.cancelled == [stop.client_order_id]
        _failing_writes(h)
        assert not NautilusTradingStrategy._cancel_allowed(h, stop.client_order_id)


def test_a_replacing_stop_held_back_is_not_written_with_the_next_order(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path, run=REGISTERED_RUN)
    _enter(h, "1", held="1")
    (first,) = stops(h)
    accept(h, first)
    h.position.avg_px_open = Decimal("125")
    _enter(h, "1", price="150", held="2")
    _writes_in_turn(h, False)  # the replacement's write ahead fails, the cover's does not
    seen: list[SectionRecord] = []
    _on_send(h, lambda _order: seen.append(_section(directory)))
    h.clock.fire("protective-cover-")
    (at_send,) = seen
    sent = {str(order.client_order_id) for order in stops(h)}
    assert {intent.order_id for intent in at_send.intents} <= sent
    assert at_send.replacements == ()


def test_an_order_known_to_neither_the_cache_nor_the_checkpoint_is_not_made_up(
    tmp_path,
) -> None:
    h, directory, reasons = _opened(tmp_path)
    _enter(h, "1", held="1")
    committed = _section(directory)
    with h._checkpoint.event():
        h.ctx.protective_slots.attach_order(POSITION_SLOT, ClientOrderId("UNKNOWN-1"), Decimal("1"))
    section = _section(directory)
    assert "UNKNOWN-1" not in {o.order_id for o in section.orders}
    assert section.state == "quarantined" and section.orders == committed.orders
    assert (BlockReason.QUARANTINED, _KEY) in reasons.active()


# ---- an event that fails half way ---------------------------------------------------


def _strategy_dispatch(h: Harness) -> None:
    """The strategy's own event handlers, run on the harness."""
    h._trade_event_handler = TradeEventHandler(h)


def _entry_event(h: Harness, quantity: str, price: str, held: str) -> NS:
    entry_id = ClientOrderId(f"ENTRY-{held}")
    order = h.order(
        OrderType.MARKET,
        client_order_id=entry_id,
        quantity=h.instrument.make_qty(Decimal(quantity)),
        order_side=OrderSide.BUY,
    )
    order.is_open = False
    order.is_closed = True
    h.ctx.order_tracker.set_entry_order(entry_id, side=1)
    h.ctx.position_tracker.set_pending_signal(
        Signal(direction=SignalDirection.ENTER_LONG, price=Decimal(price), metadata={}), None
    )
    h.position.quantity = Decimal(held)
    h.positions = [h.position]
    return NS(
        instrument_id=h.instrument.id,
        client_order_id=entry_id,
        last_qty=Decimal(quantity),
        last_px=Price.from_str(price),
        order_side=OrderSide.BUY,
        ts_event=h.now_ns,
    )


def test_a_crash_between_the_fill_and_its_entry_leaves_the_last_commit(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    _strategy_dispatch(h)
    NautilusTradingStrategy.on_order_filled(h, _entry_event(h, "1", "100", held="1"))
    committed = _section(directory)
    seen: list[SectionRecord] = []
    original = h._protective_stops.on_entry_filled

    def entry_filled(*args, **kwargs) -> None:
        seen.append(_section(directory))
        original(*args, **kwargs)

    h._protective_stops.on_entry_filled = entry_filled  # type: ignore[method-assign]
    NautilusTradingStrategy.on_order_filled(h, _entry_event(h, "1", "120", held="2"))
    (at_crash,) = seen
    assert at_crash == committed, "no new position with the old cost"


def test_an_exception_between_the_fill_and_its_entry_quarantines_as_last_committed(
    tmp_path,
) -> None:
    h, directory, reasons = _opened(tmp_path)
    _strategy_dispatch(h)
    NautilusTradingStrategy.on_order_filled(h, _entry_event(h, "1", "100", held="1"))
    committed = _section(directory)

    def broken(*_args, **_kwargs) -> None:
        raise RuntimeError("broken half way")

    h._protective_stops.on_entry_filled = broken  # type: ignore[method-assign]
    NautilusTradingStrategy.on_order_filled(h, _entry_event(h, "1", "120", held="2"))
    section = _section(directory)
    assert section.state == "quarantined"
    assert section.position == committed.position
    assert section.orders == committed.orders
    assert (BlockReason.QUARANTINED, _KEY) in reasons.active()


def test_an_exception_after_an_order_was_written_ahead_keeps_it(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    _strategy_dispatch(h)

    def broken(_order: NS) -> None:
        raise RuntimeError("the venue client failed")

    h.submit_order = broken  # type: ignore[method-assign]
    NautilusTradingStrategy.on_order_filled(h, _entry_event(h, "1", "100", held="1"))
    section = _section(directory)
    assert section.state == "quarantined"
    assert [i.trigger_price for i in section.intents] == [Decimal("90.00")]
    assert section.next_sequence == h.ctx.protective_slots.next_sequence


def _a_bar_whose_indicator_fails(h: Harness) -> None:
    def calculate(_bar: object) -> None:
        raise ZeroDivisionError("an indicator divided by zero")

    h._process_bar = calculate  # type: ignore[method-assign]
    with pytest.raises(ZeroDivisionError):
        NautilusTradingStrategy.on_core_bar(h, NS(bar_type=NS(instrument_id=h.instrument.id)))


def test_a_strategys_own_failure_that_changed_no_slot_is_no_quarantine(tmp_path) -> None:
    h, directory, reasons = _opened(tmp_path)
    _a_bar_whose_indicator_fails(h)
    assert _section(directory).state == "flat"
    assert not reasons


def test_after_a_first_commit_that_failed_a_strategys_own_failure_is_no_quarantine(
    tmp_path,
) -> None:
    h = slot_harness()
    reasons = _with_reasons(h)
    h.positions = []
    h.position.quantity = Decimal("0")
    directory = _directory(tmp_path)
    h._checkpoint.open(directory)
    _failing_writes(h)
    with h._checkpoint.event():
        _recover(h)
    _a_bar_whose_indicator_fails(h)
    assert (BlockReason.QUARANTINED, _KEY) not in reasons.active()
    _working_writes(h)
    with h._checkpoint.event():
        pass
    assert _section(directory).state == "flat"


def test_what_a_failed_commit_left_unwritten_is_not_taken_for_a_later_events_change(
    tmp_path,
) -> None:
    h, directory, reasons = _opened(tmp_path)
    _enter(h, "1", held="1")
    accept(h, stops(h)[0])
    _failing_writes(h)
    _enter(h, "1", held="2")  # its commit fails; memory has moved on from the file
    h.clock.fire("protective-cover-")
    _a_bar_whose_indicator_fails(h)
    assert (BlockReason.QUARANTINED, _KEY) not in reasons.active()
    _working_writes(h)
    with h._checkpoint.event():
        pass
    section = _section(directory)
    assert section.state == "open" and section.position is not None
    assert section.position.quantity == Decimal("2")


def test_a_bar_whose_decision_moved_a_stop_and_then_failed_quarantines(tmp_path) -> None:
    h, directory, reasons = _opened(tmp_path, run=REGISTERED_RUN)
    _enter(h, "1", held="1")
    accept(h, stops(h)[0])

    def decide(_bar: object) -> None:
        h._protective_stops.protect(h.ctx, Decimal("95"))
        raise ZeroDivisionError("an indicator divided by zero after the request")

    h._process_bar = decide  # type: ignore[method-assign]
    with pytest.raises(ZeroDivisionError):
        NautilusTradingStrategy.on_core_bar(h, NS(bar_type=NS(instrument_id=h.instrument.id)))
    section = _section(directory)
    assert section.state == "quarantined"
    assert [i.trigger_price for i in section.intents] == [Decimal("95.00")]
    assert [r.incoming for r in section.replacements] == [section.intents[0].order_id]
    assert (BlockReason.QUARANTINED, _KEY) in reasons.active()


def test_the_bar_hygiene_commits_once_what_it_settled(tmp_path) -> None:
    from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler
    from custos_toolkit_nautilus.adapter.protective_checkpoint import write_checkpoint_file

    h, directory, _ = _opened(tmp_path)
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    accept(h, stop)
    stop.is_open = False
    stop.is_closed = True  # finished at the venue with no word about it
    h._reconciler = OrderReconciler(h)
    h._sample_drawdown_baseline = lambda: None
    writes: list[bytes] = []

    def counting(path: Path, data: bytes) -> None:
        writes.append(data)
        write_checkpoint_file(path, data)

    h._checkpoint.writer = counting
    NautilusTradingStrategy._on_bar_risk_hygiene(h, NS(bar_type=NS(instrument_id=h.instrument.id)))
    assert str(stop.client_order_id) not in {o.order_id for o in _section(directory).orders}
    assert len([w for w in writes if b'"intents": []' in w]) == 1


def _bar_dispatch(h: Harness, reasons: BlockReasons) -> NS:
    """The strategy's own bar callback on the harness: its hygiene, then its decision."""
    from functools import partial

    from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler
    from custos_toolkit_nautilus.adapter.strategy_core import NautilusStrategyCore

    h._block_reasons = reasons
    h._reconciler = OrderReconciler(h)
    h._sample_drawdown_baseline = lambda: None
    h._log_error = partial(NautilusStrategyCore._log_error, h)
    h._on_bar_risk_hygiene = partial(NautilusTradingStrategy._on_bar_risk_hygiene, h)
    h.on_core_bar = partial(NautilusTradingStrategy.on_core_bar, h)
    return NS(bar_type=NS(instrument_id=h.instrument.id))


def _a_stop_gone_without_a_word(h: Harness) -> NS:
    """The slot's stop finished at the venue unannounced: the hygiene replaces it."""
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    accept(h, stop)
    stop.is_open = False
    stop.is_closed = True
    return stop


def test_a_bar_commits_its_hygiene_before_a_decision_that_fails(tmp_path) -> None:
    from custos_toolkit_nautilus.adapter.strategy_core import NautilusStrategyCore

    h, directory, reasons = _opened(tmp_path)
    gone = _a_stop_gone_without_a_word(h)
    bar = _bar_dispatch(h, reasons)

    def decide(_bar: object) -> None:
        raise ZeroDivisionError("an indicator divided by zero")

    h._process_bar = decide  # type: ignore[method-assign]
    NautilusStrategyCore.on_bar(h, bar)
    section = _section(directory)
    assert section.state == "open"
    assert {o.order_id for o in section.orders} == {str(stops(h)[-1].client_order_id)}
    assert str(gone.client_order_id) not in {o.order_id for o in section.orders}
    assert not reasons


def test_a_bar_whose_hygiene_fails_after_changing_a_slot_quarantines(tmp_path) -> None:
    from custos_toolkit_nautilus.adapter.strategy_core import NautilusStrategyCore

    h, directory, reasons = _opened(tmp_path)
    _a_stop_gone_without_a_word(h)
    committed = _section(directory)
    bar = _bar_dispatch(h, reasons)
    upkeep = h._protective_stops.maintain

    def maintain(ctx: PairContext) -> None:
        upkeep(ctx)
        raise RuntimeError("the hygiene failed after the upkeep")

    h._protective_stops.maintain = maintain  # type: ignore[method-assign]
    NautilusStrategyCore.on_bar(h, bar)
    section = _section(directory)
    assert section.state == "quarantined"
    assert section.orders == committed.orders
    assert (BlockReason.QUARANTINED, _KEY) in reasons.active()


def test_a_refusal_delivered_from_inside_submit_is_committed_with_its_event(tmp_path) -> None:
    from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler

    h, directory, _ = _opened(tmp_path)
    h._reconciler = OrderReconciler(h)
    inside: list[SectionRecord] = []

    def submit(order: NS) -> None:
        # The engine denies the order and calls back before submit_order returns.
        h.sent.append(order)
        order.is_closed = True
        NautilusTradingStrategy.on_order_denied(
            h,
            NS(
                instrument_id=h.instrument.id,
                client_order_id=order.client_order_id,
                reason="denied",
            ),
        )
        inside.append(_section(directory))

    h.submit_order = submit  # type: ignore[method-assign]
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    (at_refusal,) = inside
    assert [i.order_id for i in at_refusal.intents] == [str(stop.client_order_id)]
    assert at_refusal.position is None, "the refusal's own event did not commit"
    after = _section(directory)
    assert after.intents == () and after.position is not None
    # The refusal was handled, not only delivered: nothing keeps the refused stop, and
    # the slot waits out its cooldown before it is covered again.
    assert after.orders == ()
    slots = h.ctx.protective_slots
    assert slots.owner_of(stop.client_order_id) is None
    assert slots.repair_deadline(POSITION_SLOT) > h.now_ns


def test_a_failing_timer_after_changing_a_slot_quarantines(tmp_path) -> None:
    h, directory, reasons = _opened(tmp_path)
    _enter(h, "1", held="1")
    accept(h, stops(h)[0])
    _enter(h, "1", held="2")
    original = h._protective_stops._cover

    def broken(ctx: PairContext, name: str) -> None:
        raise RuntimeError("broken in the timer")

    h._protective_stops._cover = broken  # type: ignore[method-assign]
    h.position.quantity = Decimal("3")
    h.clock.fire("protective-cover-")
    h._protective_stops._cover = original  # type: ignore[method-assign]
    section = _section(directory)
    assert section.state == "quarantined"
    assert section.position is not None and section.position.quantity == Decimal("2")
    assert (BlockReason.QUARANTINED, _KEY) in reasons.active()


def test_a_quarantined_section_stays_as_written(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    _strategy_dispatch(h)
    NautilusTradingStrategy.on_order_filled(h, _entry_event(h, "1", "100", held="1"))

    def broken(*_args, **_kwargs) -> None:
        raise RuntimeError("broken half way")

    original = h._protective_stops.on_entry_filled
    h._protective_stops.on_entry_filled = broken  # type: ignore[method-assign]
    NautilusTradingStrategy.on_order_filled(h, _entry_event(h, "1", "120", held="2"))
    frozen = _section(directory)
    h._protective_stops.on_entry_filled = original  # type: ignore[method-assign]
    _enter(h, "1", held="3", price="130")
    h.clock.fire("protective-cover-")
    later = _section(directory)
    assert later.state == "quarantined"
    assert (later.position, later.slots, later.orders) == (
        frozen.position,
        frozen.slots,
        frozen.orders,
    )
    assert later.next_sequence >= frozen.next_sequence


def test_a_trade_result_hook_that_fails_does_not_quarantine(tmp_path) -> None:
    h, directory, reasons = _opened(tmp_path)
    _strategy_dispatch(h)
    NautilusTradingStrategy.on_order_filled(h, _entry_event(h, "1", "100", held="1"))

    def hook(_ctx: object, _pnl: object) -> None:
        raise RuntimeError("the strategy's hook failed")

    h.on_trade_closed = hook  # type: ignore[method-assign]
    h._sltp_coordinator.cancel_sl_tp_orders = lambda *_a, **_k: 0
    h.positions = []
    NautilusTradingStrategy.on_position_closed(
        h, NS(instrument_id=h.instrument.id, realized_pnl=None, ts_event=h.now_ns)
    )
    assert _section(directory).state == "flat"
    assert not reasons


def test_a_trade_result_hook_that_changed_a_slot_and_then_failed_quarantines_it(
    tmp_path,
) -> None:
    h = slot_harness()
    reasons = _with_reasons(h)
    other = _second_instrument(h)
    h.positions = []
    directory = _directory(tmp_path)
    h._checkpoint.open(directory)
    with h._checkpoint.event():
        _recover(h)
    _strategy_dispatch(h)
    NautilusTradingStrategy.on_order_filled(h, _entry_event(h, "1", "100", held="1"))

    def hook(_ctx: object, _pnl: object) -> None:
        other.protective_slots.take_sequence(h.now_ns // 1_000_000)
        raise RuntimeError("the strategy's hook failed after numbering another stop")

    h.on_trade_closed = hook  # type: ignore[method-assign]
    h._sltp_coordinator.cancel_sl_tp_orders = lambda *_a, **_k: 0
    h.positions = []
    NautilusTradingStrategy.on_position_closed(
        h, NS(instrument_id=h.instrument.id, realized_pnl=None, ts_event=h.now_ns)
    )
    assert _section(directory, "ETH-USDT.OKX").state == "quarantined"
    assert _section(directory).state == "flat", "the close the cleanup settled is committed"
    assert reasons.active() == frozenset({(BlockReason.QUARANTINED, "ETH-USDT.OKX")})


def _a_closed_position_beside_a_held_one(
    tmp_path: Path, hook: Callable[[Harness, NS], None]
) -> tuple[Harness, NS, Path, BlockReasons]:
    """BTC's position closes at the venue and its trade result reaches ``hook``, while
    ETH holds a position of its own."""
    h = slot_harness()
    reasons = _with_reasons(h)
    other = _second_instrument(h)
    h.positions = []
    directory = _directory(tmp_path)
    h._checkpoint.open(directory)
    with h._checkpoint.event():
        _recover(h)
    _strategy_dispatch(h)
    NautilusTradingStrategy.on_order_filled(h, _entry_event(h, "1", "100", held="1"))
    with h._checkpoint.event():
        other.protective_slots.position.quantity = Decimal("1")
        other.protective_slots.position.stop_price = Decimal("90")
    h.on_trade_closed = lambda _ctx, _pnl: hook(h, other)  # type: ignore[method-assign]
    h._sltp_coordinator.cancel_sl_tp_orders = lambda *_a, **_k: 0
    h.positions = []
    NautilusTradingStrategy.on_position_closed(
        h, NS(instrument_id=h.instrument.id, realized_pnl=None, ts_event=h.now_ns)
    )
    return h, other, directory, reasons


def _asks_for_no_price(h: Harness, other: NS) -> None:
    h._protective_stops.protect(other, "not a price")


def _asks_for_no_price_and_goes_on(h: Harness, other: NS) -> None:
    with pytest.raises(InvalidOperation):
        _asks_for_no_price(h, other)


@pytest.mark.parametrize("hook", [_asks_for_no_price, _asks_for_no_price_and_goes_on])
def test_a_request_that_fails_inside_a_trade_result_hook_leaves_the_close_settled(
    tmp_path, hook: Callable[[Harness, NS], None]
) -> None:
    """The request is an event of its own and fails before it changes anything: neither
    the instrument it was for nor the one just closed is quarantined for it."""
    _h, _other, directory, reasons = _a_closed_position_beside_a_held_one(tmp_path, hook)
    assert _section(directory).state == "flat"
    assert _section(directory, "ETH-USDT.OKX").state == "flat"
    assert not reasons


@pytest.mark.parametrize("goes_on", [False, True])
def test_an_event_that_fails_half_way_inside_a_hook_quarantines_what_it_changed(
    tmp_path, goes_on: bool
) -> None:
    def hook(h: Harness, other: NS) -> None:
        try:
            with h._checkpoint.event():
                other.protective_slots.take_sequence(h.now_ns // 1_000_000)
                raise RuntimeError("half way")
        except RuntimeError:
            if not goes_on:
                raise

    _h, _other, directory, reasons = _a_closed_position_beside_a_held_one(tmp_path, hook)
    assert _section(directory).state == "flat"
    assert _section(directory, "ETH-USDT.OKX").state == "quarantined"
    assert reasons.active() == frozenset({(BlockReason.QUARANTINED, "ETH-USDT.OKX")})


@pytest.mark.parametrize("hook_fails", [False, True])
def test_a_failure_before_strategy_code_is_judged_whatever_that_code_does(
    tmp_path, hook_fails: bool
) -> None:
    h, directory, reasons = _opened(tmp_path)
    with h._checkpoint.event():
        with suppress(RuntimeError), h._checkpoint.event():
            h.ctx.protective_slots.take_sequence(h.now_ns // 1_000_000)
            raise RuntimeError("half way, before the hook")
        with suppress(RuntimeError), h._checkpoint.judged("the hook"):
            if hook_fails:
                raise RuntimeError("the hook")
    assert _section(directory).state == "quarantined"
    assert (BlockReason.QUARANTINED, _KEY) in reasons.active()


def _half_way(h: Harness) -> None:
    """An event that changes BTC's slot state and then fails."""
    with pytest.raises(RuntimeError), h._checkpoint.event():
        h.ctx.protective_slots.take_sequence(h.now_ns // 1_000_000)
        raise RuntimeError("half way")


def test_a_stop_sent_while_writes_failed_is_kept_by_a_quarantine(tmp_path) -> None:
    """The first stop goes out although it cannot be written; a later event fails half
    way. Once writes succeed the file must know the stop that rests at the venue."""
    h, directory, _ = _opened(tmp_path)
    _failing_writes(h)
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    accept(h, stop)
    _half_way(h)
    _working_writes(h)
    for _ in range(2):
        with h._checkpoint.event():
            pass
        section = _section(directory)
        assert section.state == "quarantined"
        assert [(i.order_id, i.trigger_price) for i in section.intents] == [
            (str(stop.client_order_id), Decimal("90.00"))
        ]


def test_a_cancel_a_close_sent_while_writes_failed_is_kept_by_a_quarantine(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    accept(h, stop)
    stop.instrument_id = h.instrument.id
    _failing_writes(h)
    with h._checkpoint.cancels_exempt(h.instrument.id):
        assert NautilusTradingStrategy._cancel_allowed(h, stop.client_order_id)
    _half_way(h)
    _working_writes(h)
    with h._checkpoint.event():
        pass
    assert {o.order_id: o.cancel_requested for o in _section(directory).orders} == {
        str(stop.client_order_id): True
    }


@pytest.mark.parametrize("written", [True, False])
def test_a_guard_sent_after_a_quarantine_stays_with_the_section(tmp_path, written: bool) -> None:
    h, directory, _ = _opened(tmp_path)
    _enter(h, "1", held="1")
    (first,) = stops(h)
    accept(h, first)
    _half_way(h)
    frozen = _section(directory)
    assert frozen.intents == ()
    if not written:
        _failing_writes(h)
    _enter(h, "1", held="2")
    (_, guard) = stops(h)
    accept(h, guard)
    _working_writes(h)
    for _ in range(2):
        with h._checkpoint.event():
            pass
        section = _section(directory)
        assert [g.order_id for g in section.guards] == [str(guard.client_order_id)]
        assert section.intents == ()
        assert (section.position, section.orders) == (frozen.position, frozen.orders)


def test_a_replacement_under_way_at_a_quarantine_is_left_as_it_is(tmp_path) -> None:
    """Neither its acceptance nor its timeout does anything, and no new one begins."""
    h, directory, _ = _opened(tmp_path, run=REGISTERED_RUN)
    _enter(h, "1", held="1")
    (old,) = stops(h)
    accept(h, old)
    with h._checkpoint.event():
        h._protective_stops.protect(h.ctx, Decimal("95"))
    new = stops(h)[-1]
    _half_way(h)
    frozen = _section(directory)
    accept(h, new)
    h.clock.advance(31 * _SECOND)
    decision = h._protective_stops.protect(h.ctx, Decimal("96"))
    assert decision.action is StopAction.REFUSED and "quarantined" in decision.reason
    assert stops(h) == [old, new]
    assert h.cancelled == []
    assert _section(directory) == frozen
    slots = h.ctx.protective_slots
    replacement = slots.replacement(POSITION_SLOT)
    assert replacement is not None and not replacement.accepted
    assert slots.owner_of(new.client_order_id) == POSITION_SLOT, "it still covers the slot"
    assert slots.position.stop_price == Decimal("90.00")


def test_nothing_is_written_for_a_cancel_or_a_stop_a_quarantine_refuses(tmp_path) -> None:
    """Whichever way it is asked for: were it written, the file would say it had gone."""
    h, directory, _ = _opened(tmp_path)
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    accept(h, stop)
    _half_way(h)
    before = (directory / CHECKPOINT_NAME).read_bytes()
    h._protective_stops._cancel(h.ctx, stop.client_order_id)
    h._protective_stops._chase(h.ctx, stop.client_order_id)
    assert not h._checkpoint.note_cancel(h.ctx, [stop.client_order_id])
    assert h._protective_stops._send(h.ctx, POSITION_SLOT, Decimal("1"), Decimal("90")) is None
    assert (directory / CHECKPOINT_NAME).read_bytes() == before
    assert h.cancelled == [] and stops(h) == [stop]


def test_a_close_lets_out_a_quarantined_instruments_cancels_only_as_far_as_it_goes(
    tmp_path,
) -> None:
    h, _directory, _ = _opened(tmp_path)
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    accept(h, stop)
    _half_way(h)
    keeper, own = h._checkpoint, {str(stop.client_order_id)}
    elsewhere = InstrumentId.from_str("ETH-USDT.OKX")
    assert not keeper.cancels_everything(h.instrument.id)
    assert keeper.cancels_everything(elsewhere)
    with keeper.cancels_exempt(elsewhere):
        assert keeper.refuses_cancel(h.instrument.id, own)
    with keeper.cancels_exempt(h.instrument.id, [ClientOrderId("PS-other")]):
        assert keeper.refuses_cancel(h.instrument.id, own)
        assert not keeper.cancels_everything(h.instrument.id)
    with keeper.cancels_exempt(h.instrument.id, [stop.client_order_id]):
        assert not keeper.refuses_cancel(h.instrument.id, own)
    with keeper.cancels_exempt(h.instrument.id):
        assert keeper.cancels_everything(h.instrument.id)
    assert keeper.refuses_cancel(h.instrument.id, own)


def test_a_slot_order_stays_though_nothing_shows_that_it_only_reduces(tmp_path) -> None:
    """On a cash account a stop carries no reduce-only flag, and with the account
    unreadable a sell of the strategy's says nothing either: its id still does."""
    h, _directory, _ = _opened(tmp_path)
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    accept(h, stop)
    _half_way(h)
    entry = h.order(
        OrderType.LIMIT,
        client_order_id=ClientOrderId("ENTRY-1"),
        order_side=OrderSide.SELL,
        quantity=stop.quantity,
    )
    stop.is_reduce_only = False
    h.cache.account_for_venue = lambda _venue: None
    keeper = h._checkpoint
    assert keeper.refuses_cancel(h.instrument.id, {str(stop.client_order_id)})
    assert not keeper.refuses_cancel(h.instrument.id, {str(entry.client_order_id)})
    # One the cache has lost is not known to add anything.
    assert keeper.refuses_cancel(h.instrument.id, {"LOST-1"})


def test_only_a_guard_is_an_order_a_quarantine_lets_out(tmp_path) -> None:
    h, _directory, _ = _opened(tmp_path)
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    _half_way(h)
    guard = NS(client_order_id=ClientOrderId("PS-guard"), side=OrderSide.SELL)
    refuses = h._checkpoint.refuses_order
    assert refuses(h.instrument.id, guard)
    sent = GuardSent("SELL", "STOP_MARKET", Decimal("1"))
    h.ctx.protective_slots.attach_guard(guard.client_order_id, sent)
    assert not refuses(h.instrument.id, guard)
    assert refuses(h.instrument.id, stop)
    h.ctx.protective_slots.detach_order(guard.client_order_id)
    assert refuses(h.instrument.id, guard)


def test_an_order_quarantined_as_unknown_keeps_what_was_sent_unwritten(tmp_path) -> None:
    """The other way into a quarantine: found while the state is put together."""
    h, directory, _ = _opened(tmp_path)
    _failing_writes(h)
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    _working_writes(h)
    with h._checkpoint.event():
        h.ctx.protective_slots.attach_order(POSITION_SLOT, ClientOrderId("UNKNOWN-1"), Decimal("1"))
    section = _section(directory)
    assert section.state == "quarantined"
    assert [i.order_id for i in section.intents] == [str(stop.client_order_id)]


def _state_unreadable_once(h: Harness) -> None:
    build = h._checkpoint._build
    left = [ValueError("a section that cannot be built")]

    def broken(ctx: PairContext) -> SectionRecord:
        if left:
            raise left.pop()
        return build(ctx)

    h._checkpoint._build = broken  # type: ignore[method-assign]


def test_an_event_whose_opening_state_cannot_be_read_is_handled_all_the_same(tmp_path) -> None:
    h, directory, reasons = _opened(tmp_path)
    _state_unreadable_once(h)
    ran: list[bool] = []
    with suppress(ValueError):
        with h._checkpoint.event():
            ran.append(True)
            _enter(h, "1", held="1")
    assert ran == [True]
    assert len(stops(h)) == 1, "the entry's stop is placed"
    assert _section(directory).state == "open"
    assert not reasons
    (logged,) = h.log.error.call_args_list
    assert "BTC-USDT" in logged.args[0] and "a section that cannot be built" in logged.args[0]


def test_an_event_whose_opening_state_could_not_be_read_and_that_fails_quarantines(
    tmp_path,
) -> None:
    """What it changed cannot be told, so it is taken as having changed the slots."""
    h, directory, reasons = _opened(tmp_path)
    _state_unreadable_once(h)
    with pytest.raises((RuntimeError, ValueError)) as caught, h._checkpoint.event():
        raise RuntimeError("the handler failed")
    assert str(caught.value) == "the handler failed", "the event ran"
    assert _section(directory).state == "quarantined"
    assert (BlockReason.QUARANTINED, _KEY) in reasons.active()


def test_an_order_refused_before_any_commit_is_dropped_by_the_first_one(tmp_path) -> None:
    """Sent unwritten and refused while nothing could be committed: writes ahead go on
    naming it, the first whole commit ends that, and no later write brings it back."""
    h, directory, _ = _opened(tmp_path)
    _failing_writes(h)
    _enter(h, "1", held="1")
    (refused,) = stops(h)
    reject(h, refused)
    _working_writes(h)
    seen: list[SectionRecord] = []
    _on_send(h, lambda _order: seen.append(_section(directory)))
    for _ in range(2):
        h.now_ns += 31 * _SECOND
        with h._checkpoint.event():
            h._protective_stops.maintain(h.ctx)
        reject(h, stops(h)[-1])
    assert len(seen) == 2, "the slot is covered again each time"
    named = [str(refused.client_order_id) in {i.order_id for i in at.intents} for at in seen]
    assert named == [True, False]
    assert _section(directory).orders == ()


def test_a_replacing_stop_held_back_by_an_unsynced_write_is_not_written_again(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """That write is in place and names the stop; the next ones do not, and the number
    it took is not given out again."""
    h, directory, _ = _opened(tmp_path, run=REGISTERED_RUN)
    _enter(h, "1", held="1")
    accept(h, stops(h)[0])
    real_fsync = os.fsync

    def directory_sync_fails(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "Input/output error")
        real_fsync(fd)

    with h._checkpoint.event():
        with monkeypatch.context() as patched:
            patched.setattr(os, "fsync", directory_sync_fails)
            h._protective_stops.protect(h.ctx, Decimal("95"))
        (held,) = _section(directory).intents
        assert len(stops(h)) == 1
        h._protective_stops.protect(h.ctx, Decimal("96"))
        sent = stops(h)[-1]
        section = _section(directory)
        assert [i.order_id for i in section.intents] == [str(sent.client_order_id)]
        assert [r.incoming for r in section.replacements] == [str(sent.client_order_id)]
    held_id, sent_id = (
        parse_slot_order_id(held.order_id),
        parse_slot_order_id(str(sent.client_order_id)),
    )
    assert held_id is not None and sent_id is not None
    assert sent_id.sequence > held_id.sequence


# ---- two instruments in one file ------------------------------------------------------


def _second_instrument(h: Harness) -> NS:
    other = NS(**vars(h.ctx))
    other.instrument_id = InstrumentId.from_str("ETH-USDT.OKX")
    other.pair = "ETH-USDT"
    other.protective_slots = ProtectiveSlots()
    h._contexts[other.instrument_id] = other
    return other


def test_one_instrument_quarantined_leaves_the_other_committing(tmp_path) -> None:
    h = slot_harness()
    reasons = _with_reasons(h)
    other = _second_instrument(h)
    h.positions = []
    directory = _directory(tmp_path)
    h._checkpoint.open(directory)
    with h._checkpoint.event():
        _recover(h)
    _enter(h, "1", held="1")
    with pytest.raises(RuntimeError), h._checkpoint.event():
        h.ctx.protective_slots.position.stop_price = Decimal("1")
        raise RuntimeError("half way")
    assert _section(directory).state == "quarantined"
    with h._checkpoint.event():
        other.protective_slots.take_sequence(h.now_ns // 1_000_000)
    eth = _section(directory, "ETH-USDT.OKX")
    assert eth.state == "flat" and eth.cycle == other.protective_slots.cycle
    assert reasons.active() == frozenset({(BlockReason.QUARANTINED, _KEY)})


def test_a_failure_that_changed_nothing_leaves_another_instruments_unwritten_change(
    tmp_path,
) -> None:
    h = slot_harness()
    reasons = _with_reasons(h)
    other = _second_instrument(h)
    h.positions = []
    directory = _directory(tmp_path)
    h._checkpoint.open(directory)
    with h._checkpoint.event():
        _recover(h)
    _failing_writes(h)
    with h._checkpoint.event():
        other.protective_slots.take_sequence(h.now_ns // 1_000_000)  # not written
    with pytest.raises(RuntimeError), h._checkpoint.event():
        raise RuntimeError("a callback failed before it changed anything")
    assert not {reason for reason, _key in reasons.active()} & {BlockReason.QUARANTINED}


def test_an_instrument_no_longer_configured_is_kept_as_found(tmp_path) -> None:
    directory = _directory(tmp_path)
    kept = SectionRecord(
        instrument_id="SOL-USDT.OKX",
        state="quarantined",
        quarantine_reason="found so",
        quarantined_at="2026-12-20T00:00:00.000000Z",
    )
    found = Checkpoint(
        strategy_id="Harness-000",
        owner=owner_token("Harness-000"),
        sections=(kept,),
        write_sequence=4,
    )
    (directory / CHECKPOINT_NAME).write_bytes(encode_checkpoint(found))
    (directory / CHECKPOINT_NAME).chmod(0o600)
    h = slot_harness()
    _with_reasons(h)
    h.positions = []
    h._checkpoint.open(directory)
    with h._checkpoint.event():
        _recover(h)
    _enter(h, "1", held="1")
    disk = _disk(directory)
    assert disk.section("SOL-USDT.OKX") == kept
    assert disk.write_sequence > 4


# ---- across a restart ----------------------------------------------------------------


def _restart(
    h: Harness, directory: Path, *, confirmed: bool = True
) -> tuple[Harness, BlockReasons]:
    h._checkpoint.close()
    again = slot_harness()
    again._reconciliation_confirmed = "binance_perpetual" if confirmed else None
    reasons = _with_reasons(again)
    again.positions = []
    again._checkpoint.open(directory)
    again._checkpoint.restore_numbering()
    with again._checkpoint.event():
        _recover(again)
    return again, reasons


def test_a_quarantine_survives_a_restart_and_a_refusal_pause_does_not(tmp_path) -> None:
    h, directory, reasons = _opened(tmp_path)
    reasons.add(BlockReason.REJECTIONS, _KEY)
    with pytest.raises(RuntimeError), h._checkpoint.event():
        h.ctx.protective_slots.take_sequence(h.now_ns // 1_000_000)
        raise RuntimeError("half way")
    _h, after = _restart(h, directory, confirmed=False)
    assert after.active() == frozenset({(BlockReason.QUARANTINED, _KEY)})
    assert _section(directory).state == "quarantined"


def _start_again(h: Harness, directory: Path, *, confirmed: bool = False) -> None:
    """The same strategy object started once more, on a flat venue: its pairs are built
    anew. Unless ``confirmed``, nothing says the venue is really flat."""
    h._reconciliation_confirmed = "binance_perpetual" if confirmed else None
    for ctx in h._contexts.values():
        ctx.protective_slots = ProtectiveSlots()
    h.positions = []
    h._checkpoint.open(directory)
    with h._checkpoint.event():
        h._checkpoint.restore_numbering()
        _recover(h)


def test_a_reset_keeps_a_quarantine_that_could_not_be_written(tmp_path) -> None:
    h, directory, reasons = _opened(tmp_path)
    _enter(h, "1", held="1")
    accept(h, stops(h)[0])
    _failing_writes(h)
    _half_way(h)
    assert _section(directory).state == "open", "the file does not know"
    h.log.reset_mock()
    h._checkpoint.reset()
    assert reasons.active() == frozenset({(BlockReason.QUARANTINED, _KEY)})
    assert any(_KEY in call.args[0] for call in h.log.error.call_args_list)
    CheckpointLock.acquire(directory).release()  # the directory is let go all the same

    _working_writes(h)
    _start_again(h, directory)
    section = _section(directory)
    assert section.state == "quarantined"
    assert section.quarantine_reason == "an event failed after changing its slot state"
    assert reasons.active() == frozenset({(BlockReason.QUARANTINED, _KEY)})
    # Written now, it is the file that carries it: the next reset keeps nothing back.
    h._checkpoint.reset()
    assert not reasons
    _start_again(h, directory)
    assert reasons.active() == frozenset({(BlockReason.QUARANTINED, _KEY)})


def test_a_reset_writes_a_quarantine_once_more_and_then_lets_go_of_it(tmp_path) -> None:
    """The write goes by what was committed: the engine's cache may be empty by now, and
    an instrument that has nothing to do with it is left as it was."""
    h = slot_harness()
    reasons = _with_reasons(h)
    other = _second_instrument(h)
    h.positions = []
    directory = _directory(tmp_path)
    h._checkpoint.open(directory)
    with h._checkpoint.event():
        _recover(h)
    with h._checkpoint.event():
        other.protective_slots.attach_order(POSITION_SLOT, ClientOrderId("PS-other"), Decimal("1"))
        h.order(
            OrderType.STOP_MARKET,
            client_order_id=ClientOrderId("PS-other"),
            quantity=h.instrument.make_qty(Decimal("1")),
            order_side=OrderSide.SELL,
            trigger_price=Price.from_str("90.00"),
        )
    untouched = _section(directory, "ETH-USDT.OKX")
    assert [o.order_id for o in untouched.orders] == ["PS-other"]
    _failing_writes(h)
    _half_way(h)
    _working_writes(h)
    h.orders.clear()
    h.log.reset_mock()
    h._checkpoint.reset()
    assert _section(directory).state == "quarantined"
    assert _section(directory, "ETH-USDT.OKX") == untouched
    assert not reasons
    assert not h.log.error.called
    _start_again(h, directory)
    assert (BlockReason.QUARANTINED, _KEY) in reasons.active()


def test_a_quarantine_kept_over_a_reset_keeps_the_stop_sent_unwritten(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    _failing_writes(h)
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    accept(h, stop)
    _half_way(h)
    h._checkpoint.reset()
    _working_writes(h)
    _start_again(h, directory)
    section = _section(directory)
    assert [i.order_id for i in section.intents] == [str(stop.client_order_id)]


def test_a_start_that_takes_no_stop_back_leaves_a_kept_quarantine_as_it_was(tmp_path) -> None:
    """Quarantining it afresh would start from the file, which never knew the stop."""
    h, directory, _ = _opened(tmp_path)
    _failing_writes(h)
    _enter(h, "1", held="1")
    (stop,) = stops(h)
    _half_way(h)
    h._checkpoint.reset()
    _working_writes(h)
    h.ctx.protective_slots = ProtectiveSlots()
    h.ctx.protective_slots.unreclaimed = True
    h._checkpoint.open(directory)
    with h._checkpoint.event():
        _recover(h)
    section = _section(directory)
    assert section.quarantine_reason == "an event failed after changing its slot state"
    assert [i.order_id for i in section.intents] == [str(stop.client_order_id)]


def test_a_quarantine_in_place_but_not_synced_is_kept_over_a_reset(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file reads as quarantined and a crash could bring the old version back."""
    h, directory, reasons = _opened(tmp_path)
    real_fsync = os.fsync

    def directory_sync_fails(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "Input/output error")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", directory_sync_fails)
    _half_way(h)
    assert _section(directory).state == "quarantined"
    h._checkpoint.reset()
    assert reasons.active() == frozenset({(BlockReason.QUARANTINED, _KEY)})


def test_a_kept_quarantine_outlasts_a_start_that_fails_and_a_file_that_cannot_be_read(
    tmp_path,
) -> None:
    h, directory, reasons = _opened(tmp_path)
    _failing_writes(h)
    _half_way(h)
    h._checkpoint.reset()
    _working_writes(h)
    good = (directory / CHECKPOINT_NAME).read_bytes()
    (directory / CHECKPOINT_NAME).write_bytes(b"{")
    _start_again(h, directory)
    assert (BlockReason.QUARANTINED, _KEY) in reasons.active(), "held although it is flat"
    h._checkpoint.close()  # what a start that fails later does
    (directory / CHECKPOINT_NAME).write_bytes(good)
    _start_again(h, directory)
    assert _section(directory).state == "quarantined"
    assert reasons.active() == frozenset({(BlockReason.QUARANTINED, _KEY)})


@pytest.mark.parametrize("readable", [True, False])
def test_a_kept_quarantine_ends_at_a_start_confirmed_flat_whatever_the_file_is(
    tmp_path, readable: bool
) -> None:
    h, directory, reasons = _opened(tmp_path)
    _failing_writes(h)
    _half_way(h)
    h._checkpoint.reset()
    _working_writes(h)
    if not readable:
        (directory / CHECKPOINT_NAME).write_bytes(b"{")
    _start_again(h, directory, confirmed=True)
    assert (BlockReason.QUARANTINED, _KEY) not in reasons.active()
    assert not h._checkpoint.is_quarantined(h.ctx)


def test_numbering_after_a_reset_is_above_what_a_kept_quarantine_saw(tmp_path) -> None:
    from custos_toolkit_nautilus.adapter.coordinators import ProtectiveStopCoordinator

    h, directory, _ = _opened(tmp_path)
    _failing_writes(h)
    _enter(h, "1", held="1")
    sent = parse_slot_order_id(str(stops(h)[0].client_order_id))
    assert sent is not None
    _half_way(h)
    h._checkpoint.reset()
    _working_writes(h)
    h._protective_stops = ProtectiveStopCoordinator(h)
    _start_again(h, directory)
    cycle, _ = h.ctx.protective_slots.take_sequence(0, floor=h._protective_stops.cycle_floor)
    assert cycle > sent.cycle


def test_a_start_after_one_that_failed_keeps_nothing_of_it(tmp_path) -> None:
    """The failed start quarantined on file, wrote a stop ahead it could not commit, and
    let the directory go. With the file moved away the next start is a new one."""
    h, directory, reasons = _opened(tmp_path)
    before = len(os.listdir("/dev/fd"))
    _half_way(h)
    other = _second_instrument(h)
    _failing_writes(h)
    with h._checkpoint.event():
        h._checkpoint.note_send(
            other,
            ClientOrderId("PS-left"),
            slot=POSITION_SLOT,
            side="SELL",
            order_type="MARKET",
            trigger_price=None,
            quantity=Decimal("1"),
            replacement=None,
        )
    h._checkpoint.close()
    (directory / CHECKPOINT_NAME).unlink()
    _working_writes(h)
    _start_again(h, directory)
    assert not reasons
    disk = _disk(directory)
    assert [s.state for s in disk.sections] == ["flat", "flat"]
    # A write ahead carries what this start decided and nothing of the last one.
    seen: list[Checkpoint] = []
    _on_send(h, lambda _order: seen.append(_disk(directory)))
    _enter(h, "1", held="1")
    (at_send,) = seen
    eth = at_send.section("ETH-USDT.OKX")
    assert eth is not None and eth.intents == ()
    assert len(os.listdir("/dev/fd")) == before, "one directory and one lock held, as before"


def test_a_restart_writes_its_checkpoint_even_when_nothing_changed(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    before = _disk(directory).write_sequence
    _restart(h, directory)
    assert _disk(directory).write_sequence == before + 1


def test_a_position_whose_stops_are_not_taken_back_is_quarantined_on_disk(tmp_path) -> None:
    """Until the checkpoint is what a restart is judged by, a start that cannot take an
    open position's slot stops back records that it failed closed."""
    h = slot_harness(run=REGISTERED_RUN)
    reasons = _with_reasons(h)
    directory = _directory(tmp_path)
    h._checkpoint.open(directory)
    with h._checkpoint.event():
        h._protective_stops.reclaim(h.ctx, h.position)
        _recover(h)
    section = _section(directory)
    assert section.state == "quarantined"
    assert (BlockReason.QUARANTINED, _KEY) in reasons.active()


def test_numbering_after_a_restart_is_above_everything_the_checkpoint_saw(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    _enter(h, "1", held="1")
    cycle = h.ctx.protective_slots.cycle
    assert cycle is not None
    again, _ = _restart(h, directory)
    again.now_ns = 0  # a clock behind the old cycle
    taken, _ = again.ctx.protective_slots.take_sequence(
        0, floor=again._protective_stops.cycle_floor
    )
    assert taken > cycle


def test_an_instrument_new_to_the_checkpoint_numbers_above_every_cycle_it_saw(
    tmp_path,
) -> None:
    directory = _directory(tmp_path)
    seen = 1_900_000_000_000
    found = Checkpoint(
        strategy_id="Harness-000",
        owner=owner_token("Harness-000"),
        cycle_floor=seen,
        sections=(SectionRecord(instrument_id="SOL-USDT.OKX", state="flat", last_cycle=seen),),
    )
    (directory / CHECKPOINT_NAME).write_bytes(encode_checkpoint(found))
    (directory / CHECKPOINT_NAME).chmod(0o600)
    h = slot_harness()
    _with_reasons(h)
    h.positions = []
    h._checkpoint.open(directory)
    h._checkpoint.restore_numbering()
    cycle, _ = h.ctx.protective_slots.take_sequence(
        h.now_ns // 1_000_000, floor=h._protective_stops.cycle_floor
    )
    assert cycle > seen


def test_a_cycle_numbered_zero_is_a_cycle_the_numbering_stays_above(tmp_path) -> None:
    directory = _directory(tmp_path)
    found = Checkpoint(
        strategy_id="Harness-000",
        owner=owner_token("Harness-000"),
        sections=(SectionRecord(instrument_id=_KEY, state="flat", cycle=0, next_sequence=5),),
    )
    (directory / CHECKPOINT_NAME).write_bytes(encode_checkpoint(found))
    (directory / CHECKPOINT_NAME).chmod(0o600)
    h = slot_harness()
    _with_reasons(h)
    h.positions = []
    h._checkpoint.open(directory)
    h._checkpoint.restore_numbering()
    assert h._protective_stops.cycle_floor == 0
    assert h.ctx.protective_slots.last_cycle == 0


def test_a_file_of_an_unknown_version_is_left_alone_and_pauses(tmp_path) -> None:
    directory = _directory(tmp_path)
    path = directory / CHECKPOINT_NAME
    path.write_bytes(b'{"format": 99}')
    path.chmod(0o600)
    h = slot_harness()
    reasons = _with_reasons(h)
    h._checkpoint.open(directory)
    with h._checkpoint.event():
        _recover(h)
    fill_entry(h, "1")
    assert path.read_bytes() == b'{"format": 99}'
    assert reasons.active() == frozenset(
        {(BlockReason.PERSISTENCE_UNAVAILABLE, None), (BlockReason.QUARANTINED, _KEY)}
    )
    assert sorted(p.name for p in directory.iterdir()) == [CHECKPOINT_NAME, "protective-slots.lock"]


def test_with_the_bad_file_moved_away_a_restart_writes_afresh(tmp_path) -> None:
    directory = _directory(tmp_path)
    path = directory / CHECKPOINT_NAME
    path.write_bytes(b'{"format": 99}')
    path.chmod(0o600)
    h = slot_harness()
    _with_reasons(h)
    h.positions = []
    h._checkpoint.open(directory)
    h._checkpoint.close()
    os.rename(path, tmp_path / "evidence.json")
    _again, reasons = _restart(h, directory)
    assert _section(directory).state == "flat"
    assert not reasons
