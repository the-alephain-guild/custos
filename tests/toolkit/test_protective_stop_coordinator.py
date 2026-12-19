"""Slot-stop behaviour the simulated venue cannot show.

The simulated matching engine resizes resting reduce-only orders to the position and
never refuses a well-formed stop, so a venue that does neither is played here by the
shared in-memory harness: real coordinators, controlled cache and dispatch.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS

import pytest
from custos_toolkit.signals.types import Signal, SignalDirection
from custos_toolkit_nautilus.adapter.config.risk import (
    BreakEvenConfig,
    StopLossConfig,
    StopLossTrailingConfig,
    TradeRiskConfig,
)
from custos_toolkit_nautilus.adapter.coordinators import (
    OrderReconciler,
    ProtectiveStopCoordinator,
)
from custos_toolkit_nautilus.adapter.coordinators.protective_stops import SLOT_METADATA_KEY
from custos_toolkit_nautilus.adapter.protective_slots import (
    POSITION_SLOT,
    ProtectiveSlots,
    StopAction,
)
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode
from nautilus_trader.model import OrderType

from tests.toolkit._strategy_harness import Harness


class _Clock:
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


def _harness(prices: dict[str, Decimal] | None = None) -> Harness:
    h = Harness(mode=SLTPMode.STRATEGY)
    h.clock = _Clock(h)
    h.ctx.protective_slots = ProtectiveSlots()
    h.ctx.bar_type = "fixture"
    h.config.risk.trade.max_loss_pct = 0.2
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


def _entry(slot: str | None = None) -> Signal:
    metadata = {SLOT_METADATA_KEY: slot} if slot else {}
    return Signal(direction=SignalDirection.ENTER_LONG, price=Decimal("100"), metadata=metadata)


def _fill(h: Harness, quantity: str, *, slot: str | None = None, price: str = "100") -> None:
    h._protective_stops.on_entry_filled(
        h.ctx, _entry(slot), h.position, Decimal(price), Decimal(quantity)
    )


def _stops(h: Harness) -> list[NS]:
    return [o for o in h.sent if o.order_type is OrderType.STOP_MARKET]


def test_an_add_the_venue_did_not_resize_for_gets_a_delta_stop_once_settled() -> None:
    h = _harness()
    _fill(h, "1")
    assert [(o.quantity.as_decimal(), o.trigger_price.as_decimal()) for o in _stops(h)] == [
        (Decimal("1.000"), Decimal("90.00"))
    ]
    h.position.quantity = Decimal("1.5")
    _fill(h, "0.5")
    assert len(_stops(h)) == 1, "nothing is placed inside the fill itself"
    h.clock.fire()
    assert [(o.quantity.as_decimal(), o.trigger_price.as_decimal()) for o in _stops(h)] == [
        (Decimal("1.000"), Decimal("90.00")),
        (Decimal("0.500"), Decimal("90.00")),
    ]
    assert h.cancelled == [], "growth never replaces the resting stop"


def test_an_add_the_venue_already_resized_for_gets_no_delta_stop() -> None:
    h = _harness()
    _fill(h, "1")
    (first,) = _stops(h)
    h.position.quantity = Decimal("1.5")
    _fill(h, "0.5")
    first.leaves_qty = h.instrument.make_qty(Decimal("1.5"))
    h.clock.fire()
    assert _stops(h) == [first]


def test_a_part_add_gets_its_own_stop_at_once() -> None:
    h = _harness({"addon": Decimal("104")})
    _fill(h, "1")
    h.position.quantity = Decimal("1.5")
    h.position.avg_px_open = Decimal("103.333")
    _fill(h, "0.5", slot="addon", price="110")
    part = _stops(h)[-1]
    assert part.quantity.as_decimal() == Decimal("0.500")
    assert part.trigger_price.as_decimal() == Decimal("104.00")
    assert h.ctx.protective_slots.owner_of(part.client_order_id) == "addon"


def test_a_refused_slot_stop_takes_nothing_else_down_and_is_restored_after_a_cooldown() -> None:
    h = _harness({"addon": Decimal("104")})
    _fill(h, "1")
    h.position.quantity = Decimal("1.5")
    _fill(h, "0.5", slot="addon", price="110")
    position_stop, part_stop = _stops(h)
    part_stop.is_open = False
    part_stop.is_closed = True
    OrderReconciler(h).handle_order_rejected(
        NS(
            instrument_id=h.instrument.id,
            client_order_id=part_stop.client_order_id,
            reason="-2021 order would immediately trigger",
        )
    )
    assert h.cancelled == []
    h.pause.assert_not_called()
    slots = h.ctx.protective_slots
    assert slots.order_ids("addon") == []
    assert slots.order_ids(POSITION_SLOT) == [position_stop.client_order_id]

    h._protective_stops.maintain(h.ctx)
    assert len(_stops(h)) == 2, "inside the cooldown nothing is placed again"
    h.now_ns += 31_000_000_000
    h._protective_stops.maintain(h.ctx)
    restored = _stops(h)[-1]
    assert restored.quantity.as_decimal() == Decimal("0.500")
    assert restored.trigger_price.as_decimal() == Decimal("104.00")


def test_a_position_found_at_start_is_left_alone_and_new_risk_paused() -> None:
    h = _harness()
    h._protective_stops.mark_unreclaimed(h.ctx)
    h.pause.assert_called_once()
    h._protective_stops.maintain(h.ctx)
    assert h.sent == []
    decision = h._protective_stops.protect(h.ctx, Decimal("95"))
    assert decision.action is StopAction.REFUSED
    assert "restart" in decision.reason


def test_the_position_closing_cancels_every_slot_stop() -> None:
    h = _harness({"addon": Decimal("104")})
    _fill(h, "1")
    h.position.quantity = Decimal("1.5")
    _fill(h, "0.5", slot="addon", price="110")
    cancelled = h._protective_stops.on_position_closed(h.ctx)
    assert cancelled == 2
    assert sorted(h.cancelled) == sorted(o.client_order_id for o in _stops(h))
    assert h.ctx.protective_slots.order_ids() == []


def test_an_unusable_slot_name_falls_back_to_the_position_wide_stop() -> None:
    h = _harness()
    _fill(h, "1", slot="Bad-Name")
    assert [o.quantity.as_decimal() for o in _stops(h)] == [Decimal("1.000")]
    assert h.ctx.protective_slots.parts == {}


@pytest.mark.parametrize(
    "stop_loss",
    [
        StopLossConfig(trailing=StopLossTrailingConfig(enabled=True)),
        StopLossConfig(break_even=BreakEvenConfig(enabled=True)),
    ],
)
def test_strategy_mode_refuses_a_framework_rule_that_would_also_move_its_stops(
    stop_loss: StopLossConfig,
) -> None:
    with pytest.raises(ValueError, match="sl_tp_mode=strategy"):
        TradeRiskConfig(sl_tp_mode="strategy", stop_loss=stop_loss)


def test_strategy_mode_is_a_valid_mode() -> None:
    assert TradeRiskConfig(sl_tp_mode="strategy").sl_tp_mode == "strategy"
    assert SLTPMode.STRATEGY.uses_strategy_stops
    assert not SLTPMode.STRATEGY.uses_exchange_sl
    assert not SLTPMode.STRATEGY.uses_tick_monitor
    assert not SLTPMode.STRATEGY.subscribes_tick_stream
    assert not SLTPMode.STRATEGY.allows_break_even


def test_a_stop_refused_locally_before_dispatch_is_not_counted_as_coverage() -> None:
    h = _harness()
    refused: list[NS] = []

    def refuse(order: NS) -> bool:
        refused.append(order)
        return False

    h.submit_order = refuse  # type: ignore[method-assign]
    _fill(h, "1")
    assert len(refused) == 1
    assert h.ctx.protective_slots.order_ids() == [], "a stop that never left covers nothing"
    assert h.ctx.protective_slots.position.stop_price == Decimal("90.00")
