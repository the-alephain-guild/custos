"""The shared in-memory harness set up for strategy-priced slot stops.

Real coordinators over controlled cache and dispatch; orders change state only when
a test says so, which is how a venue that answers late, refuses, or never resizes
anything is played.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS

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


class Clock:
    """A clock whose alerts fire when the test says so."""

    def __init__(self, harness: Harness) -> None:
        self._harness = harness
        self.alerts: dict[str, object] = {}

    def timestamp_ns(self) -> int:
        return self._harness.now_ns

    def timer_names(self) -> list[str]:
        return list(self.alerts)

    def set_time_alert_ns(self, name: str, _alert_time_ns: int, callback) -> None:
        self.alerts[name] = callback

    def fire(self) -> None:
        alerts, self.alerts = self.alerts, {}
        for callback in alerts.values():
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
    table = {POSITION_SLOT: Decimal("90"), **(prices or {})}
    h.protective_stop_price = lambda _ctx, slot, _avg: table.get(slot)
    h._protective_stops = ProtectiveStopCoordinator(h)
    original_order = h.order

    def order_with_leaves(kind, **kw):
        order = original_order(kind, **kw)
        order.leaves_qty = order.quantity
        return order

    h.order = order_with_leaves  # type: ignore[method-assign]
    h.order_factory.market = lambda **kw: h.order(OrderType.MARKET, **kw)
    h.order_factory.stop_market = lambda **kw: h.order(OrderType.STOP_MARKET, **kw)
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
