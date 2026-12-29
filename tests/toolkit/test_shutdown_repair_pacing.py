"""How the repairs of a preserved position are paced, played on the in-memory harness with
a clock the test moves: when a repair may submit, what one repair submits, what a repair
started from inside a submission sees, and what is looked at next.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS

import pytest
from custos_toolkit.position.tracker import PositionTracker
from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler
from custos_toolkit_nautilus.adapter.coordinators.shutdown_repair import timer_name
from custos_toolkit_nautilus.adapter.orders import OrderTracker
from custos_toolkit_nautilus.adapter.protective_slots import POSITION_SLOT, ProtectiveSlots
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode
from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy
from nautilus_trader.model import InstrumentId, OrderSide, OrderType

from tests.toolkit._protective_harness import Clock, fill_entry, reject, slot_harness, stops
from tests.toolkit._strategy_harness import Harness

_S = 1_000_000_000
_POLL = 200_000_000


def _repair_alerts(h: Harness) -> dict[str, int]:
    return {name: at for name, (at, _cb) in h.clock.alerts.items() if name.startswith("shutdown-")}


def _poll(h: Harness, seconds: float, *, by: str = "poll") -> None:
    """Every 200 ms for ``seconds``, with whatever timers come due: the runner's poll, or a
    bar of the instrument (``by="bar"``)."""
    for _ in range(int(seconds * _S // _POLL)):
        h.clock.advance(_POLL)
        if by == "bar":
            bar = NS(bar_type=NS(instrument_id=h.ctx.instrument_id))
            NautilusTradingStrategy._on_bar_in_shutdown(h, bar)
        else:
            NautilusTradingStrategy.repair_protection(h)


def _exchange(policy: str | None = "preserve") -> Harness:
    """A long of 1 in ``sl_tp_mode: exchange`` with no stop at the venue."""
    h = Harness(mode=SLTPMode.EXCHANGE)
    h.clock = Clock(h)
    h._reconciler = OrderReconciler(h)
    h._shutdown_position_policy = policy
    return h


def _sent_stops(h: Harness) -> list[NS]:
    return [o for o in h.sent if o.order_type is OrderType.STOP_MARKET]


def _refused_locally(h: Harness, order: NS) -> bool:
    """A gate in front of the strategy refused ``order``: it never reaches the cache."""
    h.orders.pop(order.client_order_id, None)
    return False


def _unanswered(h: Harness) -> None:
    """What the harness sends rests nowhere yet: the venue has not answered."""
    original = h.order

    def unanswered(kind, **kw):
        order = original(kind, **kw)
        order.is_open = False
        return order

    h.order = unanswered  # type: ignore[method-assign]
    h.order_factory.stop_market = lambda **kw: h.order(OrderType.STOP_MARKET, **kw)


# ---- sl_tp_mode: strategy -----------------------------------------------------------------


@pytest.mark.parametrize("by", ["poll", "bar"])
def test_a_slot_stop_the_venue_refused_goes_out_again_ten_seconds_after_it_was_sent(by) -> None:
    """Not after its 30-second cooldown: while a shutdown lasts the cooldown is no later
    than when the next repair may submit. Once again, not once per poll or bar."""
    h = slot_harness()
    h._shutdown_position_policy = "preserve"
    fill_entry(h, "1")
    (first,) = stops(h)
    sent_at = h.now_ns
    reject(h, first)
    assert h.ctx.protective_slots.repair_deadline(POSITION_SLOT) == sent_at + 10 * _S

    _poll(h, 9.8, by=by)
    assert stops(h) == [first], "nothing inside ten seconds"
    _poll(h, 0.2, by=by)
    again = [o for o in stops(h) if o is not first]
    assert len(again) == 1, "at ten seconds"
    assert h.ctx.protective_slots.owner_of(again[0].client_order_id) == POSITION_SLOT
    _poll(h, 30, by=by)
    assert len(stops(h)) == 2, "it rests unanswered: nothing more"


def test_two_slots_short_at_once_each_get_a_stop_in_the_same_repair() -> None:
    """Both slots carry a 30-second cooldown from before the shutdown; the first stop is
    refused inside its own submission, and the runner's poll arrives from inside it too."""
    h = slot_harness({"addon": Decimal("104")})
    fill_entry(h, "1")
    h.position.quantity = Decimal("1.5")
    fill_entry(h, "0.5", slot="addon", price="110")
    for order in stops(h):
        reject(h, order)
    slots = h.ctx.protective_slots
    assert slots.repair_deadline(POSITION_SLOT) > h.now_ns + 25 * _S
    assert slots.repair_deadline("addon") > h.now_ns + 25 * _S

    h.now_ns += 5 * _S
    h._shutdown_position_policy = "preserve"
    before = len(h.sent)
    seen: dict = {}
    original = h.submit_order

    def submit_order(order) -> bool | None:
        original(order)
        if "first" not in seen:
            seen["first"] = order
            seen["next_submit"] = h._shutdown_repair.next_submit_ns(h.ctx.instrument_id)
            NautilusTradingStrategy.repair_protection(h)
            seen["after_reentry"] = len(h.sent)
            reject(h, order)
        return None

    h.submit_order = submit_order  # type: ignore[method-assign]
    NautilusTradingStrategy.repair_protection(h)
    batch = h.sent[before:]
    assert len(batch) == 2, "one stop per slot, both in this repair"
    # The position-wide slot's stop was refused and let go; the part's rests.
    assert [slots.owner_of(o.client_order_id) for o in batch] == [None, "addon"]
    assert seen["next_submit"] == h.now_ns + 10 * _S, "set before the first stop went out"
    assert seen["after_reentry"] == before + 1, "the poll from inside sent nothing"

    NautilusTradingStrategy.repair_protection(h)
    assert len(h.sent) == before + 2, "the next repair waits ten seconds"


# ---- the exchange-stop modes on the harness -----------------------------------------------


def test_a_repair_started_from_inside_a_submission_sees_the_next_time_already_set() -> None:
    h = _exchange()
    seen: list[int] = []

    def submit_order(order) -> bool:
        h.sent.append(order)
        seen.append(h._shutdown_repair.next_submit_ns(h.ctx.instrument_id))
        h._shutdown_repair.repair(h.ctx)
        return _refused_locally(h, order)

    h.submit_order = submit_order  # type: ignore[method-assign]
    start = h.now_ns
    h._shutdown_repair.repair(h.ctx)
    assert len(_sent_stops(h)) == 1, "the repair from inside sent nothing"
    assert seen == [start + 10 * _S]

    _poll(h, 9.8)
    assert len(_sent_stops(h)) == 1, "a local refusal holds the next repair ten seconds too"
    _poll(h, 0.2)
    assert len(_sent_stops(h)) == 2


@pytest.mark.parametrize("mode", [SLTPMode.EXCHANGE, SLTPMode.HYBRID])
def test_a_bar_during_the_shutdown_repairs_the_exchange_stop_modes_too(mode) -> None:
    h = _exchange()
    h._mode = mode
    h.config.risk.trade.max_loss_pct = 0.2  # the hybrid safety stop's bound
    bar = NS(bar_type=NS(instrument_id=h.ctx.instrument_id))
    NautilusTradingStrategy._on_bar_in_shutdown(h, bar)
    assert len(_sent_stops(h)) == 1
    h._shutdown_position_policy = "flatten"
    for order in _sent_stops(h):
        order.is_open, order.is_closed = False, True
    h.clock.advance(20 * _S)
    NautilusTradingStrategy._on_bar_in_shutdown(h, bar)
    assert len(_sent_stops(h)) == 1, "not while the runner flattens"


@pytest.mark.parametrize("branch", ["in flight", "no stop priced", "repair fails", "unreadable"])
def test_a_repair_that_submits_nothing_leaves_one_look_ahead_that_polls_do_not_move(
    branch,
) -> None:
    h = _exchange()
    if branch == "in flight":
        _unanswered(h)
        h._shutdown_repair.repair(h.ctx)
        h.sent.clear()
    elif branch == "no stop priced":
        h.config.risk.trade.stop_loss.method = "indicator"
        h.ctx.indicators = {}
    elif branch == "repair fails":

        def fails(_ctx, **_kw) -> None:
            raise RuntimeError("the repair failed")

        h._reconciler.ensure_exchange_sl_protection = fails  # type: ignore[method-assign]
    else:
        tracked = h.order(
            OrderType.STOP_MARKET,
            quantity=h.instrument.make_qty(Decimal("1")),
            order_side=OrderSide.SELL,
            reduce_only=True,
        )
        tracked.is_open = False
        h.ctx.order_tracker.add_sl_order(tracked.client_order_id, Decimal("1"))

        def unreadable(_order_id):
            raise RuntimeError("cache unavailable")

        h.cache.order = unreadable
    now = h.now_ns
    h._shutdown_repair.repair(h.ctx)
    assert _sent_stops(h) == []
    alerts = _repair_alerts(h)
    assert list(alerts) == [timer_name(h.ctx.instrument_id)]
    (at,) = alerts.values()
    assert at == now + 10 * _S
    if branch == "repair fails":
        assert any(
            "shutdown_protection_repair_failed" in str(call.args[0])
            for call in h.log.error.call_args_list
        )

    h.clock.advance(_S)
    NautilusTradingStrategy.repair_protection(h)
    assert _repair_alerts(h) == alerts, "a poll does not put the look off"


def test_a_stop_whose_cancel_is_under_way_is_no_cover_and_the_repair_fills_the_gap() -> None:
    """It is about to be gone. Counted, the repair would place nothing until the venue
    confirmed the cancel."""
    h = _exchange()
    leaving = h.order(
        OrderType.STOP_MARKET,
        trigger_price=Decimal("96"),
        quantity=h.instrument.make_qty(Decimal("1")),
        order_side=OrderSide.SELL,
        reduce_only=True,
    )
    leaving.is_pending_cancel = True
    h.ctx.order_tracker.add_sl_order(leaving.client_order_id, Decimal("1"))
    assert h._reconciler.covered_quantity(h.ctx, exchange_managed=False) == 0
    h._shutdown_repair.repair(h.ctx)
    (placed,) = _sent_stops(h)
    assert placed.quantity == h.instrument.make_qty(Decimal("1"))


@pytest.mark.parametrize(
    ("held", "needs"), [("0.0004", False), ("1", True)], ids=["dust", "a real holding"]
)
def test_what_a_runner_is_told_needs_a_stop_is_what_the_repair_places_one_for(held, needs) -> None:
    """One judgement for both: a holding the repair leaves alone as dust is one the runner
    is told needs no stop, and one it would cover is one the runner is told to wait for."""
    from custos_toolkit_nautilus.adapter.coordinators.shutdown_repair import stops_cover_position

    h = _exchange()
    h.position.quantity = Decimal(held)
    assert NautilusTradingStrategy.needs_protection(h, h.ctx.instrument_id) is needs
    assert NautilusTradingStrategy.needs_protection(h, str(h.ctx.instrument_id)) is needs
    assert stops_cover_position(h, h.ctx) is not needs
    h._shutdown_repair.repair(h.ctx)
    assert bool(_sent_stops(h)) is needs


def test_an_instrument_the_strategy_does_not_trade_or_cannot_judge_needs_a_stop() -> None:
    h = _exchange()
    assert NautilusTradingStrategy.needs_protection(h, "ETH-USDT.OKX") is True
    h.cache.positions_open = lambda **_kw: (_ for _ in ()).throw(RuntimeError("unreadable"))
    assert NautilusTradingStrategy.needs_protection(h, h.ctx.instrument_id) is True


_SECRET = "api_key=do-not-log-me"


@pytest.mark.parametrize("where", ["repair", "cover", "timer", "expired", "close plan"])
def test_what_a_failure_says_in_the_log_is_its_type_not_its_text(where) -> None:
    """An exception's text may carry what must never be logged: an account's settings, a
    key. The logs of a shutdown repair, its look ahead, its timer, an expiry and a close
    plan say the exception's type."""
    from custos_toolkit_nautilus.adapter.strategy_core import plan_close

    h = _exchange()
    warned: list[str] = []

    def raises(*_args, **_kw):
        raise RuntimeError(_SECRET)

    if where == "repair":
        h._reconciler.ensure_exchange_sl_protection = raises  # type: ignore[method-assign]
        h._shutdown_repair.repair(h.ctx)
    elif where == "cover":
        h.cache.orders_open = raises
        h._shutdown_repair.wake(h.ctx)
    elif where == "timer":
        h._shutdown_repair.wake(h.ctx)
        h._shutdown_repair.repair = raises  # type: ignore[method-assign]
        h.clock.advance(2 * _S)
    elif where == "expired":
        h._checkpoint = NS(event=raises)
        NautilusTradingStrategy.on_order_expired(h, NS(instrument_id=h.ctx.instrument_id))
    else:
        h.order_tracker_for = raises
        plan_close(h, h.position, warn=warned.append)
    calls = (*h.log.error.call_args_list, *h.log.warning.call_args_list)
    said = [str(call.args[0]) for call in calls] + warned
    assert said, "the failure was said"
    assert any("RuntimeError" in line for line in said)
    assert not any(_SECRET in line for line in said)


def test_the_look_ahead_repairs_without_a_bar_or_a_poll() -> None:
    h = _exchange()
    h.config.risk.trade.stop_loss.method = "indicator"  # nothing here prices one of these
    h.ctx.indicators = {}
    h._shutdown_repair.repair(h.ctx)
    assert _sent_stops(h) == []
    h.config.risk.trade.stop_loss.method = "atr"
    h.ctx.indicators = {"atr": NS(initialized=True, value=Decimal("2"))}
    h.clock.advance(10 * _S)
    assert len(_sent_stops(h)) == 1, "the timer repaired it"


def test_each_instrument_keeps_its_own_times_and_one_failing_does_not_stop_the_other() -> None:
    h = _exchange()
    eth = InstrumentId.from_str("ETH-USDT.OKX")
    tracker = PositionTracker()
    tracker.record_entry(Decimal("100"), Decimal("1"))
    other = NS(**vars(h.ctx))
    other.instrument_id, other.pair = eth, "ETH-USDT"
    other.order_tracker, other.protective_slots = OrderTracker(), ProtectiveSlots()
    other.position_tracker, other.stale_cancel_attempts = tracker, {}
    h._contexts[eth] = other
    h.positions.append(NS(**{**vars(h.position), "instrument_id": eth}))

    h._shutdown_repair.repair(h.ctx)
    assert [o.instrument_id for o in _sent_stops(h)] == [h.instrument.id]
    h.clock.advance(_S)
    h._shutdown_repair.repair(other)
    assert [o.instrument_id for o in _sent_stops(h)] == [h.instrument.id, eth], (
        "the other instrument is not held by the first one's time"
    )

    # Both lose their stops; one instrument's repair fails, the other is still repaired.
    for order in _sent_stops(h):
        order.is_open, order.is_closed = False, True
    h.clock.advance(10 * _S)
    original = h._reconciler.ensure_exchange_sl_protection

    def fails_for_eth(ctx, **kw) -> None:
        if ctx.instrument_id == eth:
            raise RuntimeError("eth repair failed")
        original(ctx, **kw)

    h._reconciler.ensure_exchange_sl_protection = fails_for_eth  # type: ignore[method-assign]
    before = len(_sent_stops(h))
    NautilusTradingStrategy.repair_protection(h)
    assert [o.instrument_id for o in _sent_stops(h)[before:]] == [h.instrument.id]
    assert timer_name(eth) in _repair_alerts(h)


@pytest.mark.parametrize("policy", [None, "flatten"])
def test_nothing_is_repaired_outside_a_preserving_shutdown(policy) -> None:
    h = _exchange(policy)
    NautilusTradingStrategy.repair_protection(h)
    h._shutdown_repair.wake(h.ctx)
    assert _sent_stops(h) == []
    assert _repair_alerts(h) == {}


def test_a_tick_strategy_is_not_repaired_or_looked_at() -> None:
    h = _exchange()
    h._mode = SLTPMode.TICK
    NautilusTradingStrategy.repair_protection(h)
    h._shutdown_repair.wake(h.ctx)
    assert h.sent == []
    assert _repair_alerts(h) == {}


def test_a_venue_accepting_a_stop_ends_the_backoff() -> None:
    h = _exchange()

    attempted_at: list[int] = []

    def submit_order(order) -> bool:
        h.sent.append(order)
        attempted_at.append(h.now_ns)
        return _refused_locally(h, order)

    h.submit_order = submit_order  # type: ignore[method-assign]
    for attempt in range(5):
        h._shutdown_repair.repair(h.ctx)
        if attempt < 4:
            h.now_ns = max(h.now_ns, h._shutdown_repair.next_submit_ns(h.ctx.instrument_id))
    assert h._shutdown_repair.local_refusals(h.ctx.instrument_id) == 5
    last_attempt = attempted_at[-1]
    h.now_ns = last_attempt + 2 * _S
    assert h._shutdown_repair.next_submit_ns(h.ctx.instrument_id) > last_attempt + 30 * _S
    h._shutdown_repair.venue_accepted(h.ctx.instrument_id)
    assert h._shutdown_repair.local_refusals(h.ctx.instrument_id) == 0
    # Back to ten seconds from the last attempt, and the look ahead with it: not the long
    # wait the refusals had built up.
    assert h._shutdown_repair.next_submit_ns(h.ctx.instrument_id) == last_attempt + 10 * _S
    assert _repair_alerts(h) == {timer_name(h.ctx.instrument_id): last_attempt + 10 * _S}
    sent = len(_sent_stops(h))
    _poll(h, 8.2)
    assert len(_sent_stops(h)) == sent + 1, "the rest of the position is covered again soon"


def test_the_stops_of_one_repair_are_one_attempt_however_the_clock_moves_between_them() -> None:
    """Two slots short at once, both stops refused here before they leave; a real clock moves
    on between the two submissions. That is one refused attempt, not two."""
    h = slot_harness({"addon": Decimal("104")})
    fill_entry(h, "1")
    h.position.quantity = Decimal("1.5")
    fill_entry(h, "0.5", slot="addon", price="110")
    for order in stops(h):
        reject(h, order)
    h.now_ns += 40 * _S
    h._shutdown_position_policy = "preserve"
    before = len(h.sent)

    def submit_order(order) -> bool:
        h.sent.append(order)
        h.now_ns += 1_000_000
        return _refused_locally(h, order)

    h.submit_order = submit_order  # type: ignore[method-assign]
    NautilusTradingStrategy.repair_protection(h)
    assert len(h.sent) == before + 2, "one stop per slot, both in this repair"
    assert h._shutdown_repair.local_refusals(h.ctx.instrument_id) == 1


@pytest.mark.parametrize("refused_first", [True, False], ids=["refused, then sent", "sent first"])
def test_an_attempt_that_sends_one_stop_brings_the_next_back_to_ten_seconds(refused_first) -> None:
    """Two slots short at once, and refused here attempt after attempt, so the repairs back
    off. Then one repair has one stop refused and the other leave, and the venue does not
    answer it. An order left: the slot still short is repaired ten seconds later, not after
    the back-off the refusals had built up."""
    h = slot_harness({"addon": Decimal("104")})
    fill_entry(h, "1")
    h.position.quantity = Decimal("1.5")
    fill_entry(h, "0.5", slot="addon", price="110")
    for order in stops(h):
        reject(h, order)
    h.now_ns += 40 * _S
    h._shutdown_position_policy = "preserve"
    key = h.ctx.instrument_id
    repair = h._shutdown_repair

    def refused(order) -> bool:
        h.sent.append(order)
        return _refused_locally(h, order)

    h.submit_order = refused  # type: ignore[method-assign]
    NautilusTradingStrategy.repair_protection(h)
    while repair.local_refusals(key) < 5:
        _poll(h, 0.2)
    assert repair.next_submit_ns(key) == h.now_ns + 40 * _S, "backing off"
    _unanswered(h)
    in_attempt: list = []
    times: list[int] = []

    def mixed(order) -> bool | None:
        in_attempt.append(order)
        times.append(h.now_ns)
        h.sent.append(order)
        if (len(in_attempt) == 1) is refused_first:
            return _refused_locally(h, order)
        return None

    h.submit_order = mixed  # type: ignore[method-assign]
    while not in_attempt:
        _poll(h, 0.2)
    attempted_at = times[0]
    assert len(in_attempt) == 2, "one stop per slot, both in this repair"
    assert repair.local_refusals(key) == 0
    assert repair.next_submit_ns(key) == attempted_at + 10 * _S
    assert _repair_alerts(h) == {timer_name(key): attempted_at + 10 * _S}
    _poll(h, 10.2)
    assert len(in_attempt) == 3, "the slot still short gets its stop ten seconds later"


def test_a_stop_sent_outside_a_repair_brings_the_next_look_back_as_well() -> None:
    """Refused here attempt after attempt, the next look is minutes away. A protective order
    of the instrument then leaves from outside a repair: the next look is ten seconds after
    it, not where the back-off had put it, and repairs without a poll or a bar."""
    h = _exchange()
    key = h.ctx.instrument_id
    repair = h._shutdown_repair

    def refused(order) -> bool:
        h.sent.append(order)
        return _refused_locally(h, order)

    h.submit_order = refused  # type: ignore[method-assign]
    repair.repair(h.ctx)
    while repair.local_refusals(key) < 8:
        h.clock.advance(_POLL)
    name = timer_name(key)
    assert _repair_alerts(h) == {name: repair.next_submit_ns(key)}
    assert repair.next_submit_ns(key) == h.now_ns + 300 * _S

    h.now_ns += _S
    repair.before_submit(key)
    repair.after_submit(key, refused=False)
    assert repair.next_submit_ns(key) == h.now_ns + 10 * _S
    assert _repair_alerts(h) == {name: h.now_ns + 10 * _S}
    sent = len(_sent_stops(h))
    h.clock.advance(10 * _S)
    assert len(_sent_stops(h)) == sent + 1, "the timer repaired it"


@pytest.mark.parametrize("held", [False, True], ids=["never held", "held by the engine"])
def test_a_stop_whose_submission_raised_is_placed_again_only_where_it_never_left(held) -> None:
    """The engine caches an order before it sends it. One that raised before the engine
    held it never left: its quantity does not stay counted as cover, and the next repair
    places it. One the engine holds may have left: it is not placed a second time."""
    h = _exchange()
    attempts: list[NS] = []

    def submit_order(order) -> bool | None:
        attempts.append(order)
        if len(attempts) == 1:
            if not held:
                h.orders.pop(order.client_order_id, None)
            raise RuntimeError("submission failed")
        h.sent.append(order)
        return None

    h.submit_order = submit_order  # type: ignore[method-assign]
    h._shutdown_repair.repair(h.ctx)
    (first,) = attempts
    registered = first.client_order_id in h.ctx.order_tracker.sl_order_ids
    assert registered is held
    _poll(h, 10.2)
    if held:
        assert attempts == [first], "it may have left: not sent again"
    else:
        assert len(attempts) == 2, "it never left: placed again after ten seconds"
        assert attempts[1].quantity == first.quantity


@pytest.mark.parametrize("held", [False, True], ids=["never held", "held by the engine"])
def test_a_stop_whose_submission_raised_while_the_cache_could_not_be_read_is_judged_later(
    held,
) -> None:
    """The submission raised, and the cache could not be read just then: the stop may have
    left, so it stays counted and is not sent again at once. Once the cache can be read, it
    is judged again. One the engine never held never left, and the next repair places it;
    one the engine holds is not placed a second time."""
    h = _exchange()
    attempts: list[NS] = []
    reads = h.cache.order
    unreadable: list[bool] = []

    def order(order_id):
        if unreadable:
            unreadable.clear()
            raise RuntimeError("the cache could not be read")
        return reads(order_id)

    h.cache.order = order

    def submit_order(submitted) -> bool | None:
        attempts.append(submitted)
        if len(attempts) == 1:
            if not held:
                h.orders.pop(submitted.client_order_id, None)
            unreadable.append(True)
            raise RuntimeError("submission failed")
        h.sent.append(submitted)
        return None

    h.submit_order = submit_order  # type: ignore[method-assign]
    h._shutdown_repair.repair(h.ctx)
    (first,) = attempts
    assert first.client_order_id in h.ctx.order_tracker.sl_order_ids, "it may have left"
    _poll(h, 9.8)
    assert attempts == [first], "not sent again at once"
    _poll(h, 10.4)
    if held:
        assert attempts == [first], "the engine holds it: not sent again"
        assert first.client_order_id in h.ctx.order_tracker.sl_order_ids
    else:
        assert len(attempts) == 2, "it never left: placed again once the cache could be read"
        assert attempts[1].quantity == first.quantity
        assert h.ctx.order_tracker.sl_order_ids == [attempts[1].client_order_id]
        assert not h.ctx.order_tracker.submission_unknown(attempts[1].client_order_id)
