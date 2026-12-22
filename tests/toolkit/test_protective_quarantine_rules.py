"""What counts as cover for a quarantined position, when its quarantine ends, what may go
out for it, and in which order a start judges and acts, on the in-memory strategy.

The first process and the restart are those of the restart tests. Each test here is about
one rule, with everything around it as it would be in a run.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from itertools import count
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler
from custos_toolkit_nautilus.adapter.protective_checkpoint import (
    CHECKPOINT_NAME,
    decode_checkpoint,
    encode_checkpoint,
)
from custos_toolkit_nautilus.adapter.protective_judgement import Finding
from custos_toolkit_nautilus.adapter.protective_order_ids import (
    owner_token,
    parse_slot_order_id,
)
from custos_toolkit_nautilus.adapter.protective_slots import POSITION_SLOT
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode
from nautilus_trader.model import ClientOrderId, InstrumentId, OrderSide, OrderType, StrategyId

from tests.toolkit._protective_harness import (
    REGISTERED_RUN,
    accept,
    cancel_confirmed,
    close,
    reject,
)
from tests.toolkit._strategy_harness import Harness
from tests.toolkit.test_protective_checkpoint_keeper import (
    _disk,
    _enter,
    _failing_writes,
    _opened,
    _second_instrument,
    _section,
    _working_writes,
)
from tests.toolkit.test_protective_restart import (
    _QUARANTINED,
    _RECORDED,
    _bar,
    _edit,
    _gone,
    _long_of_two,
    _next_id,
    _placed,
    _quarantined,
    _record,
    _restart,
    _unexplained,
    _venue_order,
)

D = Decimal
_SECOND = 1_000_000_000
_ETH = InstrumentId.from_str("ETH-USDT.OKX")
_NUMBERS = count(1)


# ---- what covers ----------------------------------------------------------------------------


@pytest.mark.parametrize("again", [False, True])
def test_a_guard_whose_cancel_was_asked_before_the_restart_covers_nothing(tmp_path, again) -> None:
    """It still rests and the slots know it, and the engine started again has no word of the
    cancel: only the file says that it is going."""
    h, directory, _stop, _ = _quarantined(tmp_path)
    (guard,) = h.sent
    _edit(
        directory,
        lambda section: replace(
            section, guards=tuple(replace(g, cancel_requested=True) for g in section.guards)
        ),
    )
    _restart(h, directory)
    assert _placed(h) == [(D("1"), D("90.00"))]
    (new,) = h.sent
    accept(h, new)
    if again:
        _restart(h, directory)
        sent = 0
    else:
        sent = 1
    _bar(h)
    cancel_confirmed(h, guard)
    _bar(h)
    assert len(h.sent) == sent, "the one put beside it covers"


def test_a_stop_that_is_no_stop_any_more_covers_nothing(tmp_path) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    stop.order_type = OrderType.LIMIT
    _restart(h, directory)
    reason = _section(directory).quarantine_reason
    assert reason is not None and reason.startswith(Finding.TYPE_CHANGED.value)
    # Nor does it give the price: the file has what the stop's was.
    assert _placed(h) == [(D("2"), _RECORDED)]
    _bar(h)
    assert len(h.sent) == 1


def test_a_guard_on_its_way_covers_only_the_side_it_was_sent_for(tmp_path) -> None:
    """The guard of the long has not reached the cache when the position turns over."""
    h, _directory, _stop, _ = _quarantined(tmp_path)
    _unexplained(h, "1", OrderSide.BUY, held="4")
    on_its_way = h.sent[-1]
    del h.orders[on_its_way.client_order_id]
    _unexplained(h, "1", OrderSide.BUY, held="5")
    assert _placed(h)[-1] == (D("1"), D("90.00")), "of the five, one is on its way"
    del h.orders[h.sent[-1].client_order_id]
    h.position.avg_px_open = 90.0
    sent = len(h.sent)
    _unexplained(h, "7", OrderSide.SELL, held="-2", price="90")
    (guard,) = h.sent[sent:]
    assert (guard.side, guard.quantity.as_decimal()) == (OrderSide.BUY, D("2"))
    del h.orders[guard.client_order_id]
    _unexplained(h, "1", OrderSide.SELL, held="-3", price="90")
    assert [o.quantity.as_decimal() for o in h.sent[sent:]] == [D("2"), D("1")]


def _on_cash(h: Harness) -> None:
    held = NS(as_decimal=lambda: D("10"))
    account = NS(account_type="CASH", balance_total=lambda _currency: held)
    h.cache.account_for_venue = lambda _venue: account


def test_on_a_cash_account_what_covers_carries_no_flag(tmp_path) -> None:
    """There a stop is a plain sell of the strategy's own. It covers all the same, and so
    does the guard for what it leaves, bar after bar and over another restart."""
    h, directory, stop = _long_of_two(tmp_path)
    _on_cash(h)
    stop.is_reduce_only = False
    h.position.quantity = D("3")
    _restart(h, directory)
    assert _placed(h) == [(D("1"), D("90.00"))]
    (guard,) = h.sent
    assert not guard.is_reduce_only
    accept(h, guard)
    for _ in range(3):
        h.now_ns += 3600 * _SECOND
        _bar(h)
    assert len(h.sent) == 1
    _restart(h, directory)
    _bar(h)
    assert h.sent == []


def test_on_a_cash_account_another_strategys_sell_covers_nothing(tmp_path) -> None:
    """The venue's orders are the account's: what somebody else sells is not this
    position's, nor in the way of ending its quarantine."""
    h, directory, stop = _long_of_two(tmp_path)
    _on_cash(h)
    stop.is_reduce_only = False
    other = _venue_order(h, "theirs-1", "2", reduce_only=False)
    other.strategy_id = StrategyId("Other-001")
    assert not _restart(h, directory), "it is no stranger either"


def test_an_exit_at_the_market_refused_like_a_stop_is_not_sent_again_at_once(tmp_path) -> None:
    """A stop that would trigger at once leaves at the market. The same words about that
    order are no reason for another: it waits like any refused guard."""
    h, _directory, _stop, _ = _quarantined(tmp_path)
    _unexplained(h, "1", OrderSide.BUY, held="4")
    reject(h, h.sent[-1], "-2021: Order would immediately trigger")
    exit_order = h.sent[-1]
    assert exit_order.order_type is OrderType.MARKET
    sent = len(h.sent)
    reject(h, exit_order, "-2021: Order would immediately trigger")
    assert len(h.sent) == sent
    h.now_ns += 31 * _SECOND
    _bar(h)
    assert len(h.sent) == sent + 1


def test_a_short_holding_too_small_to_buy_back_is_added_to_with_its_sign(tmp_path) -> None:
    h, directory, _ = _opened(tmp_path)
    h.position.quantity, h.position.is_long = D("0.0004"), False
    h.positions = [h.position]
    h.protective_stop_price = lambda *_args: None
    assert not _restart(h, directory, confirmed=True)
    _unexplained(h, "1", OrderSide.SELL, held="-1.0004")
    assert not h._checkpoint.is_quarantined(h.ctx), "it adds up with what was there"
    assert [o.side for o in h.sent] == [OrderSide.BUY]


# ---- when a quarantine ends --------------------------------------------------------------------


def _warned(h: Harness, what: str) -> int:
    return sum(what in call.args[0] for call in h.log.warning.call_args_list)


def test_a_quarantine_outlasts_the_position_while_anybodys_protective_order_rests(
    tmp_path,
) -> None:
    """A stop placed by hand would act on whatever is opened next. It is not the strategy's
    to cancel, so it is named, once, and the pause stays until it is gone."""
    h, directory, stop, reasons = _quarantined(tmp_path)
    (guard,) = h.sent
    manual = _venue_order(h, "manual-1", "1")
    entry = _venue_order(h, "manual-2", "1", side=OrderSide.BUY, reduce_only=False)
    _gone(h)
    h._protective_stops.on_position_closed(h.ctx)
    cancel_confirmed(h, stop)
    cancel_confirmed(h, guard)
    for _ in range(3):
        _bar(h)
    assert _QUARANTINED in reasons.active() and _section(directory).state == "quarantined"
    assert manual.client_order_id not in h.cancelled
    assert _warned(h, "manual-1") == 1 and _warned(h, "manual-2") == 0
    # The start judges it the same way.
    assert _QUARANTINED in _restart(h, directory, confirmed=True).active()
    close(manual)  # nothing tells the strategy of it
    reasons = _restart(h, directory, confirmed=True)
    assert not reasons and entry.is_open


def test_the_quarantine_ends_on_the_bar_after_the_last_foreign_order_is_gone(tmp_path) -> None:
    h, directory, stop, reasons = _quarantined(tmp_path)
    (guard,) = h.sent
    manual = _venue_order(h, "manual-1", "1", side=OrderSide.BUY)
    _gone(h)
    h._protective_stops.on_position_closed(h.ctx)
    cancel_confirmed(h, stop)
    cancel_confirmed(h, guard)
    _bar(h)
    assert _QUARANTINED in reasons.active(), "with nothing held, whatever only reduces counts"
    close(manual)
    _bar(h)
    assert not reasons and _section(directory).state == "flat"


def test_a_report_of_no_position_that_nothing_confirms_does_not_end_one(tmp_path) -> None:
    """The cancel of the last stop is no word that the position is gone."""
    h, directory, stop = _long_of_two(tmp_path)
    _gone(h)
    reasons = _restart(h, directory, confirmed=False)
    cancel_confirmed(h, stop)
    _bar(h)
    assert _QUARANTINED in reasons.active() and _section(directory).state == "quarantined"


def test_a_close_that_ended_one_quarantine_does_not_end_the_next(tmp_path) -> None:
    h, _directory, stop, reasons = _quarantined(tmp_path)
    (guard,) = h.sent
    _gone(h)
    h._protective_stops.on_position_closed(h.ctx)
    cancel_confirmed(h, stop)
    cancel_confirmed(h, guard)
    assert not reasons
    with h._checkpoint.event():
        h._checkpoint.quarantine(h.ctx, "flat, and in doubt again")
    _bar(h)
    assert _QUARANTINED in reasons.active(), "no position has been closed since"


def test_what_a_quarantine_sent_unwritten_is_not_written_once_it_ended(tmp_path) -> None:
    """The next position's first stop is written ahead of itself alone: the last guard is
    done, and a restart would miss it."""
    h, directory, stop, reasons = _quarantined(tmp_path)
    _failing_writes(h)
    _unexplained(h, "1", OrderSide.BUY, held="4")
    late = h.sent[-1]
    accept(h, late)
    _gone(h)
    h._protective_stops.on_position_closed(h.ctx)
    for order in (stop, *h.sent):
        cancel_confirmed(h, order)
    assert _QUARANTINED not in reasons.active()
    _working_writes(h)
    files: list[bytes] = []
    submit = h.submit_order

    def at_send(order: NS) -> None:
        files.append((directory / CHECKPOINT_NAME).read_bytes())
        submit(order)

    h.submit_order = at_send
    _enter(h, "1", held="1")
    owner = owner_token("Harness-000")
    ahead = decode_checkpoint(files[0], strategy_id="Harness-000", owner=owner)
    (section,) = ahead.sections
    named = {r.order_id for r in (*section.orders, *section.intents, *section.guards)}
    assert str(h.sent[-1].client_order_id) in named
    assert str(late.client_order_id) not in named


# ---- the order of a start --------------------------------------------------------------------------


def test_a_start_judges_everything_before_it_acts_and_guards_before_it_restores(tmp_path) -> None:
    """The first instrument is as recorded, with a cancel to ask for again and a stop to
    place; the second fails closed and wants a guard. The guard goes first all the same."""
    h, directory, stop = _long_of_two(tmp_path)
    other = _second_instrument(h)
    h._contexts = {_ETH: other, h.instrument.id: h.ctx}
    let_go = _venue_order(h, _next_id(stop, step=40))
    let_go.instrument_id = _ETH
    btc = _section(directory)
    eth = replace(
        btc,
        instrument_id=str(_ETH),
        orders=(_record(let_go, state="retired", cancel_requested=True),),
        next_sequence=btc.next_sequence + 60,
    )
    path = directory / CHECKPOINT_NAME
    path.write_bytes(encode_checkpoint(replace(_disk(directory), sections=(btc, eth))))
    h.positions.append(
        NS(
            quantity=D("2"),
            avg_px_open=D("100"),
            is_long=True,
            is_closed=False,
            side="LONG",
            instrument_id=_ETH,
            ts_opened=0,
        )
    )
    h.position.quantity = D("3")
    done: list[str] = []

    def watch(harness: Harness) -> None:
        recovery = harness._protective_stops.recovery
        judge, submit, cancel = recovery._judge, harness.submit_order, harness.cancel_order

        def judged(ctx):
            seen = judge(ctx)
            done.append(f"judged {ctx.pair}")
            return seen

        def submitted(order: NS) -> None:
            done.append(f"placed for {order.instrument_id}")
            submit(order)

        def cancelled(order: NS, *_args) -> None:
            done.append(f"cancelled for {order.instrument_id}")
            cancel(order)

        recovery._judge = judged
        harness.submit_order, harness.cancel_order = submitted, cancelled

    from custos_toolkit_nautilus.adapter.protective_checkpoint import write_checkpoint_file

    def write(where: Path, data: bytes) -> None:
        done.append("written")
        write_checkpoint_file(where, data)

    reasons = _restart(h, directory, also=watch, writer=write)
    assert reasons.active() == frozenset({_QUARANTINED})
    assert not h._checkpoint.is_quarantined(other)
    assert done[:2] == ["judged ETH-USDT", "judged BTC-USDT"]
    acts = [each for each in done if each != "written"]
    assert acts[2:] == [
        f"placed for {h.instrument.id}",
        f"cancelled for {_ETH}",
        f"placed for {_ETH}",
    ]


# ---- quarantined while the state is put together --------------------------------------------------


def test_what_the_commit_quarantines_is_guarded_and_written_in_the_same_event(tmp_path) -> None:
    """An order neither the cache nor the file knows is found when the event is over."""
    h, directory, stop = _long_of_two(tmp_path)
    with h._checkpoint.event():
        h.position.quantity = D("3")
        h.ctx.protective_slots.attach_order(POSITION_SLOT, ClientOrderId("UNKNOWN-1"), D("1"))
    assert _placed(h)[1:] == [(D("1"), D("90.00"))]
    section = _section(directory)
    assert section.state == "quarantined" and "UNKNOWN-1" in (section.quarantine_reason or "")
    assert [g.order_id for g in section.guards] == [str(h.sent[-1].client_order_id)]
    assert [o.order_id for o in section.orders] == [str(stop.client_order_id)]
    _bar(h)
    assert len(h.sent) == 2


def test_a_guard_refused_at_once_there_is_still_part_of_the_event(tmp_path) -> None:
    h, directory, _stop = _long_of_two(tmp_path)
    submit = h.submit_order

    def refused(order: NS) -> None:
        submit(order)
        reject(h, order)

    h.submit_order = refused
    with h._checkpoint.event():
        h.position.quantity = D("3")
        h.ctx.protective_slots.attach_order(POSITION_SLOT, ClientOrderId("UNKNOWN-1"), D("1"))
    assert len(h.sent) == 2
    section = _section(directory)
    assert section.state == "quarantined" and section.guards == ()


def _long_of_two_each(tmp_path: Path) -> tuple[Harness, Path, NS]:
    """Both instruments hold two, the second one with no stop and nothing said of it."""
    h, directory, _stop = _long_of_two(tmp_path)
    other = _second_instrument(h)
    h.positions.append(NS(**{**vars(h.position), "instrument_id": _ETH}))
    with h._checkpoint.event():
        pass
    return h, directory, other


def test_an_instrument_quarantined_while_another_is_guarded_is_guarded_too(tmp_path) -> None:
    """All within the event: the answer to the first one's guard fails half way through what
    it does to the second."""
    h, directory, other = _long_of_two_each(tmp_path)
    submit = h.submit_order

    def answered(order: NS) -> None:
        submit(order)
        if order.instrument_id == h.instrument.id:
            with h._checkpoint.event():
                other.protective_slots.take_sequence(0)
                raise RuntimeError("half way")

    h.submit_order = answered
    with h._checkpoint.event():
        h.position.quantity = D("3")
        h._checkpoint.quarantine(h.ctx, "a test")
    assert [(o.instrument_id, o.quantity.as_decimal()) for o in h.sent[1:]] == [
        (h.instrument.id, D("1")),
        (_ETH, D("2")),
    ]
    assert len(_section(directory, str(_ETH)).guards) == 1


def test_a_state_that_cannot_be_put_together_keeps_no_other_position_unguarded(tmp_path) -> None:
    h, _directory, other = _long_of_two_each(tmp_path)
    build = h._checkpoint._build

    def broken(ctx: NS):
        if ctx is other:
            raise ValueError("a section that cannot be built")
        return build(ctx)

    h._checkpoint._build = broken
    with h._checkpoint.event():
        h.position.quantity = D("3")
        h._checkpoint.quarantine(h.ctx, "a test")
    assert [o.quantity.as_decimal() for o in h.sent[1:]] == [D("1")]


# ---- a replacement a flatten caught half way --------------------------------------------------------


@pytest.mark.parametrize("accepted", [True, False])
def test_a_replacement_caught_half_way_covers_nothing_after_the_flatten(tmp_path, accepted) -> None:
    """The runner cancels what rests. The old stop is going either way; the new one is going
    with it, or has no answer yet and may never have reached the venue."""
    h, _directory, old = _long_of_two(tmp_path, run=REGISTERED_RUN)
    h._protective_stops.protect(h.ctx, D("95"))
    new = h.sent[-1]
    if accepted:
        accept(h, new)
    h._shutdown_position_policy = "flatten"
    for order in (old, new):
        if order.is_open:
            h.cancel_order(order)
    h._shutdown_position_policy = "preserve"
    sent = len(h.sent)
    h._protective_stops.cover_after_flatten(h.ctx)
    assert _placed(h)[sent:] == [(D("2"), D("95.00") if accepted else D("90.00"))]
    assert new.is_pending_cancel and old.is_pending_cancel
    assert h.ctx.protective_slots.replacements() == {}
    # The cancels are answered, and the bars go on: one stop is what is left.
    accept(h, h.sent[-1])
    cancel_confirmed(h, old)
    cancel_confirmed(h, new)
    h.clock.advance(60 * _SECOND)
    _bar(h)
    assert len(h.sent) == sent + 1


# ---- what may go out --------------------------------------------------------------------------------


def _order(h: Harness, side: OrderSide, quantity: str) -> NS:
    """An order built and not sent: the cache does not have it."""
    order = h.order(
        OrderType.MARKET,
        client_order_id=ClientOrderId(f"C-{next(_NUMBERS)}"),
        order_side=side,
        quantity=h.instrument.make_qty(D(quantity)),
    )
    del h.orders[order.client_order_id]
    return order


@pytest.mark.parametrize(
    ("side", "quantity", "goes"),
    [
        (OrderSide.SELL, "3", True),
        (OrderSide.SELL, "2", True),
        (OrderSide.SELL, "3.001", False),
        (OrderSide.BUY, "1", False),
    ],
)
def test_a_close_built_for_a_quarantined_position_may_only_close_it(
    tmp_path, side, quantity, goes
) -> None:
    h, _directory, _stop, _ = _quarantined(tmp_path)
    refuses = h._checkpoint.refuses_order
    order = _order(h, side, quantity)
    assert refuses(h.instrument.id, order), "nobody said it was one"
    order = _order(h, side, quantity)
    h._checkpoint.close_built(order)
    assert refuses(h.instrument.id, order) is not goes


def test_the_leave_to_close_is_for_one_order_of_one_instrument(tmp_path) -> None:
    h, _directory, _stop, _ = _quarantined(tmp_path)
    other = _second_instrument(h)
    with h._checkpoint.event():
        h._checkpoint.quarantine(other, "a test")
    refuses = h._checkpoint.refuses_order
    built = _order(h, OrderSide.SELL, "1")
    h._checkpoint.close_built(built)
    assert refuses(h.instrument.id, _order(h, OrderSide.SELL, "1")), "another order"
    h.positions.append(NS(**{**vars(h.position), "instrument_id": _ETH}))
    assert refuses(_ETH, built), "another instrument"
    assert refuses(h.instrument.id, built), "a leave refused once is gone"


def test_closes_still_working_count_against_what_is_held(tmp_path) -> None:
    h, _directory, _stop, _ = _quarantined(tmp_path)
    refuses = h._checkpoint.refuses_order
    first = _order(h, OrderSide.SELL, "2")
    h._checkpoint.close_built(first)
    assert not refuses(h.instrument.id, first)
    h.orders[first.client_order_id] = first
    second = _order(h, OrderSide.SELL, "2")
    h._checkpoint.close_built(second)
    assert refuses(h.instrument.id, second), "two and two are more than three"
    first.leaves_qty = h.instrument.make_qty(D("1"))
    third = _order(h, OrderSide.SELL, "2")
    h._checkpoint.close_built(third)
    assert not refuses(h.instrument.id, third), "one is left of the first"
    fourth = _order(h, OrderSide.SELL, "3")
    h._checkpoint.close_built(fourth)
    close(first)  # cancelled with one unfilled
    assert not refuses(h.instrument.id, fourth), "nothing is working"


@pytest.mark.parametrize("quarantined", [True, False])
def test_a_close_the_cache_has_already_is_not_counted_twice(tmp_path, quarantined) -> None:
    """Whoever stands between may have put it there before it is submitted."""
    h = _quarantined(tmp_path)[0] if quarantined else _long_of_two(tmp_path)[0]
    held = h.position.quantity
    whole = _order(h, OrderSide.SELL, str(held))
    h.orders[whole.client_order_id] = whole
    h._checkpoint.close_built(whole)
    assert not h._checkpoint.refuses_order(h.instrument.id, whole)
    more = _order(h, OrderSide.SELL, "1")
    h._checkpoint.close_built(more)
    assert h._checkpoint.refuses_order(h.instrument.id, more), "the first one is working"


def test_a_close_in_a_list_has_no_leave_and_loses_none(tmp_path) -> None:
    h, _directory, _stop, _ = _quarantined(tmp_path)
    refuses = h._checkpoint.refuses_order
    one, other = _order(h, OrderSide.SELL, "2"), _order(h, OrderSide.SELL, "2")
    for order in (one, other):
        h._checkpoint.close_built(order)
    assert refuses(h.instrument.id, one, listed=True)
    assert not refuses(h.instrument.id, other)


@pytest.mark.parametrize(
    ("side", "quantity", "goes"),
    [
        (OrderSide.SELL, "2", True),
        (OrderSide.SELL, "1", True),
        (OrderSide.SELL, "2.001", False),
        (OrderSide.BUY, "1", False),
    ],
)
@pytest.mark.parametrize("listed", [False, True])
def test_a_plain_close_is_measured_with_nothing_quarantined_too(
    tmp_path, side, quantity, goes, listed
) -> None:
    """By itself. In a list none goes, whatever it would do."""
    h, _directory, _stop = _long_of_two(tmp_path)
    refuses = h._checkpoint.refuses_order
    order = _order(h, side, quantity)
    assert not refuses(h.instrument.id, order, listed=listed), "an order like any other"
    h._checkpoint.close_built(order)
    goes = goes and not listed
    assert refuses(h.instrument.id, order, listed=listed) is not goes
    # What was refused once was given up: a position opened since is not its to close.
    h.position.quantity, h.position.is_long = D("5"), side is OrderSide.SELL
    assert refuses(h.instrument.id, order) is not goes


def test_a_reduce_only_close_may_come_in_a_list_with_nothing_quarantined(tmp_path) -> None:
    """The venue keeps that one from opening the other side."""
    h, _directory, _stop = _long_of_two(tmp_path)
    order = _order(h, OrderSide.SELL, "2")
    order.is_reduce_only = True
    h._checkpoint.close_built(order)
    assert not h._checkpoint.refuses_order(h.instrument.id, order, listed=True)


def test_a_plain_close_of_another_instrument_or_of_nothing_is_refused(tmp_path) -> None:
    h, _directory, _stop = _long_of_two(tmp_path)
    _second_instrument(h)
    refuses = h._checkpoint.refuses_order
    order = _order(h, OrderSide.SELL, "1")
    h._checkpoint.close_built(order)
    h.positions.append(NS(**{**vars(h.position), "instrument_id": _ETH}))
    assert refuses(_ETH, order)
    order = _order(h, OrderSide.SELL, "1")
    h._checkpoint.close_built(order)
    _gone(h)
    assert refuses(h.instrument.id, order)


def test_a_reduce_only_close_is_the_venues_to_measure(tmp_path) -> None:
    """It cannot open anything, and what the cache says of the position may lag."""
    h, _directory, _stop = _long_of_two(tmp_path)
    order = _order(h, OrderSide.SELL, "3")
    order.is_reduce_only = True
    h._checkpoint.close_built(order)
    assert not h._checkpoint.refuses_order(h.instrument.id, order)


@pytest.mark.parametrize("mode", [m for m in SLTPMode if not m.uses_strategy_stops])
def test_in_another_mode_a_close_goes_out_as_before(tmp_path, mode) -> None:
    h, _directory, _stop = _long_of_two(tmp_path)
    h._mode = mode
    order = _order(h, OrderSide.SELL, "9")
    h._checkpoint.close_built(order)
    assert not h._checkpoint.refuses_order(h.instrument.id, order)


def test_a_slot_order_nobody_tracks_is_refused_and_a_tracked_one_is_not(tmp_path) -> None:
    h, _directory, stop = _long_of_two(tmp_path)
    slots, refuses = h.ctx.protective_slots, h._checkpoint.refuses_order
    assert not refuses(h.instrument.id, stop)
    slots.retire_order(stop.client_order_id)
    assert not refuses(h.instrument.id, stop), "still one of its own, on its way out"
    slots.detach_order(stop.client_order_id)
    assert refuses(h.instrument.id, stop)
    theirs = _order(h, OrderSide.SELL, "1")
    theirs.client_order_id = ClientOrderId(
        replace(
            parse_slot_order_id(str(stop.client_order_id)), owner=owner_token("Other-001")
        ).encode()
    )
    assert not refuses(h.instrument.id, theirs), "nothing says it is a slot's here"


# ---- what a refused order takes back ---------------------------------------------------------------


@pytest.mark.parametrize("reduce_only", [False, True])
def test_only_a_plain_close_gives_the_one_plain_attempt_back(tmp_path, reduce_only) -> None:
    """After the plain one was spent an exit goes out reduce-only again. That one being
    refused here says nothing about the plain one, which did reach the venue."""
    h, _directory, _stop = _long_of_two(tmp_path)
    tracker = h.ctx.order_tracker
    tracker.record_reduce_only_refusal()
    tracker.mark_plain_close_submitted()
    order = _order(h, OrderSide.SELL, "2")
    order.is_reduce_only = reduce_only
    tracker.add_close_order(order.client_order_id)
    OrderReconciler(h).settle_withheld(h.ctx, order)
    assert tracker.plain_close_submitted is reduce_only
    assert tracker.close_order_ids == [] and tracker.reduce_only_refused


def test_an_order_that_is_no_close_gives_no_attempt_back(tmp_path) -> None:
    h, _directory, _stop = _long_of_two(tmp_path)
    h.ctx.order_tracker.mark_plain_close_submitted()
    OrderReconciler(h).settle_withheld(h.ctx, _order(h, OrderSide.SELL, "2"))
    assert h.ctx.order_tracker.plain_close_submitted


@pytest.mark.parametrize("tracked", [True, False])
def test_an_entry_taken_back_is_no_reversal_any_more(tmp_path, tracked) -> None:
    """The next close of the position would otherwise be taken for the entry's first half.
    An order that is not the entry leaves the entry's flag alone."""
    h, _directory, _stop = _long_of_two(tmp_path)
    order = _order(h, OrderSide.SELL, "4")
    entry = order if tracked else _order(h, OrderSide.SELL, "4")
    h.ctx.order_tracker.set_entry_order(entry.client_order_id, -1)
    h.ctx.pending_entry_is_reversal = True
    OrderReconciler(h).settle_withheld(h.ctx, order)
    assert h.ctx.pending_entry_is_reversal is not tracked
    assert (h.ctx.order_tracker.entry_order_id is None) is tracked


def test_an_order_taken_back_leaves_no_signal_behind(tmp_path) -> None:
    h, _directory, stop = _long_of_two(tmp_path)
    order = _order(h, OrderSide.SELL, "2")
    h._order_signal_map = {str(order.client_order_id): "s-1", str(stop.client_order_id): "s-2"}
    OrderReconciler(h).settle_withheld(h.ctx, order)
    assert h._order_signal_map == {str(stop.client_order_id): "s-2"}


def test_closes_of_another_instrument_do_not_count_against_this_one(tmp_path) -> None:
    h, _directory, _stop, _ = _quarantined(tmp_path)
    _second_instrument(h)
    elsewhere = _order(h, OrderSide.SELL, "2")
    elsewhere.instrument_id = _ETH
    h._checkpoint.close_built(elsewhere)
    h.orders[elsewhere.client_order_id] = elsewhere
    here = _order(h, OrderSide.SELL, "3")
    h._checkpoint.close_built(here)
    assert not h._checkpoint.refuses_order(h.instrument.id, here)


def test_a_change_is_refused_for_a_quarantined_instrument_and_for_what_nobody_knows(
    tmp_path,
) -> None:
    h, directory, stop = _long_of_two(tmp_path)
    _second_instrument(h)
    eth = _venue_order(h, "eth-1")
    eth.instrument_id = _ETH
    refuses = h._checkpoint.refuses_change
    unknown = ClientOrderId("nobodys")
    assert not refuses([stop.client_order_id, eth.client_order_id, unknown])
    h._contexts.pop(_ETH)
    h.position.quantity = D("3")
    _restart(h, directory)
    refuses = h._checkpoint.refuses_change
    assert refuses([stop.client_order_id])
    assert refuses([eth.client_order_id, stop.client_order_id]), "one of them is enough"
    assert not refuses([eth.client_order_id])
    assert refuses([unknown])
