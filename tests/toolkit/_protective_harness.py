"""The shared in-memory harness set up for strategy-priced slot stops.

Real coordinators over controlled cache and dispatch; orders change state only when
a test says so, which is how a venue that answers late, refuses, or never resizes
anything is played.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS

import pytest
from custos_toolkit.signals.types import Signal, SignalDirection
from custos_toolkit_nautilus.adapter.coordinators import ProtectiveStopCoordinator
from custos_toolkit_nautilus.adapter.coordinators.protective_stops import SLOT_METADATA_KEY
from custos_toolkit_nautilus.adapter.protective_replacement import (
    RunDeclaration,
    RunEnvironment,
)
from custos_toolkit_nautilus.adapter.protective_slots import POSITION_SLOT, ProtectiveSlots
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode
from nautilus_trader.model import OmsType, OrderType

from tests.toolkit._strategy_harness import Harness

# The one venue the replacement table registers.
REGISTERED_RUN = RunDeclaration(RunEnvironment.BACKTEST, use_reduce_only=True)


@pytest.fixture
def any_venue_measured(monkeypatch):
    """Let ``sl_tp_mode: strategy`` be declared for any testnet or live venue, as if a
    reduce-only close with stops resting had been measured on it. For tests about what a
    testnet or live run does once it is deployed; whether it is deployed is tested on its
    own (test_strategy_venue_capability.py)."""
    from custos_toolkit_nautilus.adapter import trading_strategy

    monkeypatch.setattr(trading_strategy, "reduce_only_close_measured", lambda _key: True)


class Clock:
    """A clock whose alerts fire when the test says so."""

    def __init__(self, harness: Harness) -> None:
        self._harness = harness
        self.alerts: dict[str, tuple[int, object]] = {}

    def timestamp_ns(self) -> int:
        return self._harness.now_ns

    def timer_names(self) -> list[str]:
        return list(self.alerts)

    def set_time_alert_ns(self, name: str, alert_time_ns: int, callback) -> None:
        self.alerts[name] = (alert_time_ns, callback)

    def cancel_timer(self, name: str) -> None:
        self.alerts.pop(name, None)

    def fire(self, prefix: str = "protective-cover-") -> None:
        """Fire the alerts whose name starts with ``prefix``, whenever they are due."""
        due = {n: a for n, a in self.alerts.items() if n.startswith(prefix)}
        for name in due:
            del self.alerts[name]
        for _at, callback in due.values():
            callback(None)

    def advance(self, ns: int) -> None:
        """Move time on by ``ns`` and fire every alert that came due."""
        self._harness.now_ns += ns
        due = {n: a for n, a in self.alerts.items() if a[0] <= self._harness.now_ns}
        for name in due:
            del self.alerts[name]
        for _at, callback in due.values():
            callback(None)


def slot_harness(
    prices: dict[str, Decimal] | None = None, *, run: RunDeclaration | None = None
) -> Harness:
    """A long of 1 at 100 in ``sl_tp_mode: strategy`` on a margin account.

    ``prices`` gives each slot's initial stop (the position-wide slot defaults to 90);
    ``run`` is what the runner declared, none by default.
    """
    h = Harness(mode=SLTPMode.STRATEGY)
    h.clock = Clock(h)
    h.ctx.protective_slots = ProtectiveSlots()
    h.ctx.bar_type = "fixture"
    h.config.risk.trade.max_loss_pct = 0.2
    h.config.trading.connector = "binance_perpetual"
    h.config.oms_type = OmsType.NETTING
    h.cache.account_for_venue = lambda _venue: NS(account_type="MARGIN")
    h.run_declaration = run
    # The start-up reconciliation is known to have seen the venue; a test that is about
    # not knowing says so.
    h._reconciliation_confirmed = "binance_perpetual"
    h.checkpoint_directory = None
    table = {POSITION_SLOT: Decimal("90"), **(prices or {})}
    h.protective_stop_price = lambda _ctx, slot, _avg: table.get(slot)
    h._protective_stops = ProtectiveStopCoordinator(h)
    original_order = h.order

    def order_with_leaves(kind, **kw):
        # As the engine has it once submitted: neither open nor closed until the venue
        # answers.
        order = original_order(kind, **kw)
        order.leaves_qty = order.quantity
        order.filled_qty = h.instrument.make_qty(Decimal("0"))
        order.is_open = False
        order.is_pending_cancel = False
        return order

    h.order = order_with_leaves  # type: ignore[method-assign]
    h.order_factory.market = lambda **kw: h.order(OrderType.MARKET, **kw)
    h.order_factory.stop_market = lambda **kw: h.order(OrderType.STOP_MARKET, **kw)
    h.bars = [NS(close=Decimal("105"), ts_event=0)]
    h.queried: list[str] = []
    h.query_order = lambda order: h.queried.append(order.client_order_id)
    recorded_cancel = h.cancel_order

    def cancel_order(order, *_args) -> None:
        # The engine ignores a cancel of an order whose cancel is still unanswered.
        if order.is_pending_cancel or order.is_closed:
            return
        order.is_pending_cancel = True
        recorded_cancel(order)

    h.cancel_order = cancel_order  # type: ignore[method-assign]
    return h


def entry(slot: str | None = None) -> Signal:
    metadata = {SLOT_METADATA_KEY: slot} if slot else {}
    return Signal(direction=SignalDirection.ENTER_LONG, price=Decimal("100"), metadata=metadata)


def fill_entry(h: Harness, quantity: str, *, slot: str | None = None, price: str = "100") -> None:
    h._protective_stops.on_entry_filled(
        h.ctx, entry(slot), h.position, Decimal(price), Decimal(quantity)
    )


def stops(h: Harness) -> list[NS]:
    return [o for o in h.sent if o.order_type is OrderType.STOP_MARKET]


def close(order: NS) -> None:
    order.is_open = False
    order.is_closed = True
    order.is_pending_cancel = False


def accept(h: Harness, order: NS) -> None:
    """The venue accepted ``order``."""
    order.is_open = True
    h._protective_stops.on_accepted(h.ctx, order.client_order_id)


def cancel_confirmed(h: Harness, order: NS) -> None:
    close(order)
    h._protective_stops.on_canceled(h.ctx, order.client_order_id)


def cancel_refused(h: Harness, order: NS, reason: str = "busy") -> None:
    """The venue refused to cancel ``order``; it is back to what it was."""
    from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler

    order.is_pending_cancel = False
    OrderReconciler(h).handle_order_cancel_rejected(
        NS(instrument_id=h.instrument.id, client_order_id=order.client_order_id, reason=reason)
    )


def reject(h: Harness, order: NS, reason: str = "refused") -> None:
    """The venue rejected ``order``."""
    from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler

    close(order)
    OrderReconciler(h).handle_order_rejected(
        NS(instrument_id=h.instrument.id, client_order_id=order.client_order_id, reason=reason)
    )


def fill(h: Harness, order: NS, quantity: str, *, position_left: str, price: str = "90") -> None:
    """``order`` fills ``quantity``; the venue then reports ``position_left``."""
    q = Decimal(quantity)
    order.leaves_qty = h.instrument.make_qty(order.leaves_qty.as_decimal() - q)
    order.filled_qty = h.instrument.make_qty(order.filled_qty.as_decimal() + q)
    if order.leaves_qty.as_decimal() <= 0:
        close(order)
    else:
        order.is_open = True
    h.position.quantity = Decimal(position_left)
    if h.position.quantity <= 0:
        h.positions = []
    h._protective_stops.on_fill(
        h.ctx,
        NS(
            client_order_id=order.client_order_id,
            last_qty=q,
            last_px=Decimal(price),
            ts_event=h.now_ns,
        ),
    )
