"""The tick full-position exit keeps its three defences, checked by what it does.

These tests used to read the method's source text: that it contained
``s.close_position(``, ``TimeInForce.IOC``, ``reduce_only=True``, ``resting_reduce_only``
and ``is_reduce_only``, and did not contain ``order_factory.market``. A cash account's
close cannot take that shape -- it carries no reduce-only flag and is submitted as a
market order, because the runner's safety gate refuses a plain ``close_position`` -- so
the text assertions were replaced by the behaviour they stood for, on a margin account
where that behaviour is unchanged:

  1. ``can_submit_close`` in-flight/cooldown gate (protection 1)
  2. cancel before close in simulation, preserve live margin stops until flat
  3. ``mark_closing`` in-flight gate after submit (protection 3)

and the close itself is the native ``close_position`` with IOC and reduce-only.
"""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("nautilus_trader")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _strategy_harness import Harness  # noqa: E402
from custos_toolkit_nautilus.adapter.protective_replacement import RunDeclaration  # noqa: E402
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode  # noqa: E402
from custos_toolkit_nautilus.adapter.tick_monitor import TickMonitorManager  # noqa: E402
from nautilus_trader.model import (  # noqa: E402
    AccountType,
    OrderSide,
    OrderType,
    Price,
    TimeInForce,
)


def _margin_close() -> Harness:
    monitor = TickMonitorManager(mode="tick", tp_method="fixed", tp_fixed_pct=Decimal("0.02"))
    monitor.init_position(Decimal("100"), True)
    h = Harness(mode=SLTPMode.TICK, monitor=monitor)
    h.cache.account_for_venue = lambda _venue: NS(account_type=AccountType.MARGIN)
    return h


def test_a_margin_full_close_is_native_ioc_and_reduce_only() -> None:
    h = _margin_close()

    h.tick("103")

    assert h.sent == [], "no hand-built order on a margin account"
    assert len(h.closed) == 1
    (position,), kwargs = h.closed[0]
    assert position is h.position
    assert kwargs == {"time_in_force": TimeInForce.IOC, "reduce_only": True}


def test_the_close_arms_the_in_flight_gate() -> None:
    h = _margin_close()

    h.tick("103")

    assert h.ctx.order_tracker.can_submit_close(h.now_ns) is False


def test_a_close_in_flight_is_not_sent_again() -> None:
    h = _margin_close()

    h.tick("103")
    h.tick("103")

    assert len(h.closed) == 1


def test_resting_protection_is_cancelled_before_the_close() -> None:
    h = _margin_close()
    stop = h.order(
        OrderType.STOP_MARKET,
        quantity=h.instrument.make_qty(Decimal("1")),
        order_side=OrderSide.SELL,
        reduce_only=True,
        trigger_price=Price.from_str("90.00"),
    )
    h.ctx.order_tracker.add_sl_order(stop.client_order_id, Decimal("1"))

    h.tick("103")

    assert h.cancelled == [stop.client_order_id]
    assert h.closed == [], "the close waits for the next tick"


def _live_hybrid(*, tracked: bool = True):
    monitor = TickMonitorManager(mode="hybrid", tp_method="fixed", tp_fixed_pct=Decimal("0.02"))
    monitor.init_position(Decimal("100"), True)
    h = Harness(mode=SLTPMode.HYBRID, monitor=monitor)
    h.cache.account_for_venue = lambda _venue: NS(account_type=AccountType.MARGIN)
    h.run_declaration = RunDeclaration.of("live")
    stop = h.order(
        OrderType.STOP_MARKET,
        quantity=h.instrument.make_qty(Decimal("1")),
        order_side=OrderSide.SELL,
        reduce_only=True,
        trigger_price=Price.from_str("90.00"),
    )
    if tracked:
        h.ctx.order_tracker.add_exchange_sl_order(stop.client_order_id, Decimal("1"))
    return h, stop


@pytest.mark.parametrize("tracked", [True, False])
def test_live_tick_close_keeps_protection_and_does_not_need_a_second_tick(tracked):
    h, stop = _live_hybrid(tracked=tracked)
    h.tick("103")
    assert not h.cancelled
    assert h.closed == [((h.position,), {"time_in_force": TimeInForce.IOC, "reduce_only": True})]
    assert h.ctx.exit_expected_until_ns == 0
    if tracked:
        assert h.ctx.order_tracker.exchange_sl_order_ids == [stop.client_order_id]
    h.tick("104")
    assert len(h.closed) == 1 and not h.cancelled


@pytest.mark.parametrize("location", ["open", "inflight", "emulated"])
def test_a_partly_filled_close_blocks_a_duplicate_after_the_timer_without_losing_the_stop(location):
    h, stop = _live_hybrid()
    pending = h.order(
        OrderType.MARKET, order_side=OrderSide.SELL, quantity=Decimal("1"), reduce_only=True
    )
    pending.leaves_qty = h.position.quantity = Decimal("0.6")
    pending.filled_qty = Decimal("0.4")
    if location != "open":
        pending.is_open = False
        setattr(h.cache, "orders_" + location, lambda **kw: [pending])
    h.ctx.order_tracker.mark_closing(h.now_ns, 5_000_000_000)
    h.advance(6)
    h.tick("103")
    assert not h.closed and not h.cancelled
    assert h.ctx.order_tracker.exchange_sl_order_ids == [stop.client_order_id]


def test_a_live_tick_never_closes_another_strategys_position():
    h, _ = _live_hybrid()
    other = NS(**vars(h.position))
    other.strategy_id = "another"
    h.positions.insert(0, other)
    h.tick("103")
    assert len(h.closed) == 1 and h.closed[0][0][0] is h.position
    assert not h.cancelled


def test_a_pending_take_profit_is_cancelled_once_and_only_the_residual_is_closed():
    h, stop = _live_hybrid()
    target = h.order(
        OrderType.LIMIT, order_side=OrderSide.SELL, quantity=Decimal("0.4"), reduce_only=True
    )
    h.ctx.order_tracker.add_tp_order(target.client_order_id)
    h.cache.orders_inflight = lambda **kw: [target]
    h.tick("103")
    target.is_pending_cancel = True
    h.tick("103")
    assert h.cancelled == [target.client_order_id] and not h.closed

    # The take-profit filled before its cancellation was confirmed.
    target.is_closed = True
    target.is_open = False
    h.position.quantity = Decimal("0.6")
    h.tick("103")
    assert h.cancelled == [target.client_order_id]
    assert len(h.closed) == 1 and h.closed[0][0][0].quantity == Decimal("0.6")
    assert h.closed[0][1]["reduce_only"] is True
    assert h.ctx.order_tracker.exchange_sl_order_ids == [stop.client_order_id]


@pytest.mark.parametrize("case", ["foreign", "two_own", "flat"])
def test_no_tick_order_or_cancellation_without_one_identifiable_position(case):
    h, _ = _live_hybrid()
    if case == "foreign":
        h.position.strategy_id = "other"
    elif case == "two_own":
        h.positions.append(NS(**vars(h.position)))
    else:
        h.positions.clear()
    h.tick("103")
    assert not h.closed and not h.cancelled and not h.sent


def test_synchronous_server_refusal_keeps_the_longer_backoff():
    h, _ = _live_hybrid()

    def refuse(position, **kw):
        h.closed.append((position, kw))
        h.ctx.order_tracker.set_close_cooldown(h.now_ns, 60_000_000_000)

    h.close_position = refuse
    h.tick("103")
    h.advance(6)
    h.tick("103")
    assert len(h.closed) == 1 and not h.cancelled
    h.advance(55)
    h.tick("103")
    assert len(h.closed) == 2 and not h.cancelled
