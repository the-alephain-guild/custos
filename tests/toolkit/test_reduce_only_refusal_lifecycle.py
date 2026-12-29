"""A venue's refusal of the reduce-only form is evidence about one position only, and
``plans_plain_close`` says what the next close would send without sending it.

The refusal earns the one plain close of the position it was recorded for. A refusal that
reaches a flat instrument, one of a close of the previous position that arrives once the
next has opened, and one of an order the cache cannot show do not: the next close keeps the
reduce-only form. A netting position closed and opened again keeps its id; only its
``ts_opened`` changes, which is what begins a new lifecycle. An add does not.
"""

from __future__ import annotations

import types
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler  # noqa: E402
from custos_toolkit_nautilus.adapter.coordinators.trade_event_handler import (  # noqa: E402
    TradeEventHandler,
    observe_lifecycle,
)
from custos_toolkit_nautilus.adapter.orders import OrderTracker  # noqa: E402
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode  # noqa: E402
from custos_toolkit_nautilus.adapter.strategy_core import NautilusStrategyCore  # noqa: E402
from nautilus_trader.model import AccountType, OrderSide, OrderType, Quantity  # noqa: E402

from tests.toolkit._shutdown_engine import Recorded, mode_config  # noqa: E402
from tests.toolkit._strategy_harness import Harness  # noqa: E402
from tests.toolkit.test_protective_checkpoint_on_engine import _engine  # noqa: E402
from tests.toolkit.test_protective_quarantine_on_engine import _bars  # noqa: E402
from tests.toolkit.test_protective_slots_on_engine import _PRICES, _enter, _exit  # noqa: E402
from tests.toolkit.test_spot_close_form import _SPOT, _Accounts, _recording_factory  # noqa: E402

_REFUSED = "-2022 ReduceOnly Order is rejected"
_NOT_ATTRIBUTED = "reduce_only_refusal_not_attributed"


# ---- whose refusal it is ------------------------------------------------------------------


def _close(h: Harness, order_id: str, *, built_at: int) -> NS:
    """A reduce-only close the strategy built at ``built_at`` and the venue has done with."""
    order = h.order(
        OrderType.MARKET,
        client_order_id=order_id,
        quantity=h.instrument.make_qty(Decimal("1")),
        order_side=OrderSide.SELL,
        reduce_only=True,
    )
    order.ts_init = built_at
    order.is_open, order.is_closed = False, True
    h.ctx.order_tracker.add_close_order(order.client_order_id)
    return order


def _refused(h: Harness, order_id: str) -> None:
    OrderReconciler(h).handle_order_rejected(
        NS(instrument_id=h.instrument.id, client_order_id=order_id, reason=_REFUSED)
    )


def _not_attributed(h: Harness) -> list[str]:
    return [
        str(call.args[0])
        for call in h.log.warning.call_args_list
        if _NOT_ATTRIBUTED in str(call.args[0])
    ]


def _reopened(h: Harness, at: int) -> None:
    """The position closed and opened again at ``at``: same id, a new ``ts_opened``, seen
    by the fill that opened it."""
    h.position.ts_opened = at
    h.now_ns = at
    observe_lifecycle(h, h.ctx)


def test_a_refusal_of_this_positions_own_close_is_its_evidence() -> None:
    h = Harness(mode=SLTPMode.EXCHANGE)
    _close(h, "C-1", built_at=5)
    _refused(h, "C-1")
    assert h.ctx.order_tracker.reduce_only_refused
    assert _not_attributed(h) == []


def test_a_refusal_reaching_a_flat_instrument_is_nobodys_evidence() -> None:
    h = Harness(mode=SLTPMode.EXCHANGE)
    h.positions.clear()
    _close(h, "C-LATE", built_at=5)
    _refused(h, "C-LATE")
    assert not h.ctx.order_tracker.reduce_only_refused
    (line,) = _not_attributed(h)
    assert "open_positions=0" in line


def test_a_refusal_of_an_order_the_cache_cannot_show_is_nobodys_evidence() -> None:
    h = Harness(mode=SLTPMode.EXCHANGE)
    h.ctx.order_tracker.add_close_order("C-GONE")
    _refused(h, "C-GONE")
    assert not h.ctx.order_tracker.reduce_only_refused
    (line,) = _not_attributed(h)
    assert "order_unreadable" in line


def test_the_previous_positions_refusal_arriving_last_is_not_the_next_ones() -> None:
    h = Harness(mode=SLTPMode.EXCHANGE)
    _close(h, "C-A", built_at=10)
    _reopened(h, at=50)
    h.now_ns = 60
    _refused(h, "C-A")
    assert not h.ctx.order_tracker.reduce_only_refused
    (line,) = _not_attributed(h)
    assert "order_ts_init=10 lifecycle_start=50" in line

    # The next position's own close, refused, is its evidence.
    _close(h, "C-B", built_at=70)
    _refused(h, "C-B")
    assert h.ctx.order_tracker.reduce_only_refused


def test_a_refusal_recorded_before_a_flip_is_not_the_new_positions() -> None:
    h = Harness(mode=SLTPMode.EXCHANGE)
    _close(h, "C-A", built_at=10)
    _refused(h, "C-A")
    assert h.ctx.order_tracker.reduce_only_refused
    _reopened(h, at=50)
    assert not h.ctx.order_tracker.reduce_only_refused, "a new lifecycle, nothing refused yet"


def test_an_add_keeps_the_refusal_and_the_spent_plain_attempt() -> None:
    h = Harness(mode=SLTPMode.EXCHANGE)
    _close(h, "C-1", built_at=5)
    _refused(h, "C-1")
    tracker = h.ctx.order_tracker
    tracker.mark_plain_close_submitted()
    h.position.quantity = Decimal("2")  # an add or a partial fill: same ts_opened
    h.now_ns += 1_000
    observe_lifecycle(h, h.ctx)
    assert tracker.reduce_only_refused
    assert tracker.plain_close_submitted, "an add does not give the plain attempt back"


def test_a_refusal_ahead_of_the_stops_fill_is_cleared_by_the_confirmed_close() -> None:
    h = Harness(mode=SLTPMode.EXCHANGE)
    _close(h, "C-1", built_at=5)
    _refused(h, "C-1")  # the stop's fill that closes the position is not reported yet
    assert h.ctx.order_tracker.reduce_only_refused
    h.positions.clear()
    h._sltp_coordinator.cancel_sl_tp_orders = lambda *_a, **_k: 0
    TradeEventHandler(h).handle_position_closed(
        NS(instrument_id=h.instrument.id, realized_pnl=None, ts_event=h.now_ns)
    )
    assert not h.ctx.order_tracker.reduce_only_refused
    assert not h.ctx.order_tracker.plain_close_submitted


# ---- plans_plain_close says what the close would send ---------------------------------------

_CLOSE_METHODS = (
    "plans_plain_close",
    "close_all_positions_with_fallback",
    "_close_position_with_fallback",
    "_close_order_built",
    "_spot_exit_waits",
    "_log_warning",
    "spot_reserve_for",
)


def _closer(tracker: OrderTracker, accounts: _Accounts, *, refuse: bool = False) -> NS:
    position = NS(
        is_closed=False,
        is_long=True,
        is_short=False,
        quantity=Quantity.from_str("0.00630"),
        instrument_id=_SPOT.id,
    )
    s = NS(log=MagicMock(), created=[], submitted=[], closed=[])
    s.cache = NS(
        positions_open=lambda instrument_id=None: [position],
        instrument=lambda _instrument_id: _SPOT,
        account_for_venue=accounts,
    )
    s.order_factory = _recording_factory(s.created)

    def submit_order(order):
        s.submitted.append(order)
        return False if refuse else None

    s.submit_order = submit_order
    s.close_position = lambda _position, **kw: s.closed.append(kw)
    for name in _CLOSE_METHODS:
        setattr(s, name, types.MethodType(getattr(NautilusStrategyCore, name), s))
    s.order_tracker_for = lambda _instrument_id: tracker
    return s


def _tracker(*, refused: bool, spent: bool) -> OrderTracker:
    tracker = OrderTracker()
    if refused:
        tracker.record_reduce_only_refusal()
    if spent:
        tracker.mark_plain_close_submitted()
    return tracker


def _state(tracker: OrderTracker) -> tuple:
    return (
        tracker.reduce_only_refused,
        tracker.plain_close_submitted,
        tracker.close_reject_count,
        tuple(tracker.close_order_ids),
    )


def _sent_plain(s: NS) -> bool:
    plain_submitted = any(not created["reduce_only"] for created in s.created)
    plain_native = any(kw.get("reduce_only") is False for kw in s.closed)
    return plain_submitted or plain_native


@pytest.mark.parametrize(
    ("account", "refused", "spent", "plain"),
    [
        pytest.param(AccountType.MARGIN, False, False, False, id="nothing refused"),
        pytest.param(AccountType.MARGIN, True, False, True, id="refused, attempt unused"),
        pytest.param(AccountType.MARGIN, True, True, False, id="refused, attempt spent"),
        pytest.param(AccountType.CASH, False, False, True, id="cash account"),
        pytest.param("unreadable", False, False, False, id="account unreadable"),
        pytest.param("unreadable", True, False, True, id="unreadable, refused, unused"),
    ],
)
def test_plans_plain_close_is_what_the_close_then_sends(account, refused, spent, plain) -> None:
    accounts = _Accounts(None, raises=True) if account == "unreadable" else _Accounts(account)
    tracker = _tracker(refused=refused, spent=spent)
    s = _closer(tracker, accounts)
    before = _state(tracker)

    answer = s.plans_plain_close(_SPOT.id)

    assert answer is plain
    assert _state(tracker) == before, "asking changes nothing"
    assert (s.created, s.submitted, s.closed) == ([], [], []), "asking sends nothing"
    s.close_all_positions_with_fallback(_SPOT.id)
    assert _sent_plain(s) is answer


def test_no_open_position_plans_no_plain_close() -> None:
    s = _closer(_tracker(refused=True, spent=False), _Accounts(AccountType.MARGIN))
    s.cache.positions_open = lambda instrument_id=None: []
    assert s.plans_plain_close(_SPOT.id) is False


def test_a_plain_close_refused_locally_is_not_sent_again_and_spends_nothing() -> None:
    tracker = _tracker(refused=True, spent=False)
    s = _closer(tracker, _Accounts(AccountType.MARGIN), refuse=True)
    s.close_all_positions_with_fallback(_SPOT.id)
    assert len(s.submitted) == 1, "one attempt, not sent again in another form"
    assert s.closed == [], "no reduce-only close goes out instead"
    assert not tracker.plain_close_submitted, "the one plain attempt is still there"
    assert s.plans_plain_close(_SPOT.id) is True


# ---- the lifecycle on the engine ------------------------------------------------------------


def test_the_lifecycle_follows_the_position_through_an_add_a_close_and_a_new_open(
    tmp_path,
) -> None:
    seen: dict = {}

    def look(label: str):
        def act(s, ctx) -> None:
            positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
            seen[label] = (
                ctx.order_tracker.lifecycle_start_ns,
                int(positions[0].ts_opened) if positions else None,
                ctx.order_tracker.plain_close_submitted,
            )
            if label == "opened":
                ctx.order_tracker.mark_plain_close_submitted()

        return act

    script = {0: _enter("600"), 2: _enter("220"), 4: _exit(), 6: _enter("600")}
    after = {1: look("opened"), 3: look("added"), 5: look("closed"), 7: look("reopened")}
    strategy = Recorded(mode_config(tmp_path, "exchange"), script, _PRICES, after)
    engine = _engine(strategy, _bars(10))
    try:
        engine.run()
    finally:
        engine.dispose()

    opened_at, opened_ts, _ = seen["opened"]
    assert opened_at == opened_ts, "the lifecycle began when the fill that opened it arrived"
    assert seen["added"] == (opened_at, opened_ts, True), "an add changes nothing"
    assert seen["closed"][1] is None and seen["closed"][2] is False
    reopened_at, reopened_ts, _ = seen["reopened"]
    assert reopened_ts > opened_ts
    assert reopened_at == reopened_ts
