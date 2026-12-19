"""Strategy-priced protective stops: placement, coverage and bookkeeping.

Used in the ``strategy`` SL/TP mode, where the strategy prices its own exchange
stops through slots (``adapter.protective_slots``). The position-wide slot covers
the whole position; part slots cover what their own entries filled.

Coverage is counted from the venue's view of the orders, not from what was asked:
an order's open quantity is what it still protects. When the position grows, the
missing quantity is covered by one more stop at the slot's price rather than by
replacing the resting one, so growth needs nothing from the venue beyond placing an
order. A venue may resize resting reduce-only orders to the position on its own (the
simulated matching engine does), and its report of that can arrive after the fill, so
the position-wide stop's coverage is checked once the fill has settled: a moment
later rather than inside the fill. A part slot's own stop is placed at once, so an
add to a part is never without a stop of its own meanwhile.

A part stop that the venue enlarges beyond its slot is counted and reported: such a
stop would close more than its part when it triggers.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, cast

from nautilus_trader.common import LogColor
from nautilus_trader.model import ClientOrderId, Quantity

from custos_toolkit_nautilus.adapter.orders import StopLossSubmitter
from custos_toolkit_nautilus.adapter.protective_slots import (
    POSITION_SLOT,
    ProtectiveSlot,
    StopAction,
    StopDecision,
    decide_stop,
    outer_bound,
    stop_side,
    validate_slot_name,
)
from custos_toolkit_nautilus.adapter.signal_correlation import make_signal_tag
from custos_toolkit_nautilus.adapter.strategy_core import read_order_form

if TYPE_CHECKING:
    from custos_toolkit.signals.types import Signal
    from nautilus_trader.model import OrderFilled, OrderUpdated

    from custos_toolkit_nautilus.adapter.pair_context import PairContext
    from custos_toolkit_nautilus.adapter.runtime_types import Position
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy

SLOT_METADATA_KEY = "protective_slot"
# Between two attempts to restore missing coverage, so a venue that keeps refusing
# a stop is not asked again on every bar.
_REPAIR_COOLDOWN_NS = 30_000_000_000
# How long after a fill the position-wide stop's coverage is checked, so a venue's own
# resizing of resting reduce-only orders has been reported by then.
_SETTLE_NS = 1_000_000_000


def slot_name_of(signal: Signal) -> str:
    """The slot an entry signal is made for; the position-wide slot when unnamed."""
    raw = signal.metadata.get(SLOT_METADATA_KEY) if signal.metadata else None
    if raw is None or raw == POSITION_SLOT:
        return POSITION_SLOT
    if not isinstance(raw, str):
        raise ValueError(f"{SLOT_METADATA_KEY} must be a string, got {type(raw).__name__}")
    return validate_slot_name(raw)


class ProtectiveStopCoordinator:
    """Places and accounts for slot stops. Dependencies are reached through the strategy."""

    def __init__(self, strategy: NautilusTradingStrategy) -> None:
        self._strategy = strategy

    # ---- entry side -------------------------------------------------------------

    def on_entry_filled(
        self,
        ctx: PairContext,
        signal: Signal,
        position: Position | None,
        fill_price: object,
        quantity: Quantity | Decimal | None,
    ) -> None:
        """An entry lot filled: grow its slot and make sure every slot is covered."""
        s = self._strategy
        if position is None or quantity is None:
            return
        try:
            name = slot_name_of(signal)
        except ValueError as exc:
            s.log.error(
                f"[{ctx.pair}] Entry carried an unusable slot name ({exc}); "
                "its quantity is protected by the position-wide stop only",
                color=LogColor.RED,
            )
            name = POSITION_SLOT
        slots = ctx.protective_slots
        self._refresh_position(ctx, position)
        if name != POSITION_SLOT:
            slots.record_part_fill(name, Decimal(str(quantity)), Decimal(str(fill_price)))
            self._cover(ctx, name)
        if slots.position.stop_price is None:
            self._cover(ctx, POSITION_SLOT)
        else:
            self._cover_once_settled(ctx)

    # ---- the strategy's request -------------------------------------------------

    def protect(
        self,
        ctx: PairContext,
        stop_price: Decimal,
        *,
        slot: str = POSITION_SLOT,
        loosen_reason: str | None = None,
    ) -> StopDecision:
        """Move ``slot``'s stop to ``stop_price`` under the slot price rules."""
        s = self._strategy
        slots = ctx.protective_slots
        target = slots.slot(slot)
        if slots.unreclaimed:
            return self._refused(ctx, slot, "slot stops are not reclaimed after the restart")
        if target is None or target.quantity <= 0:
            return self._refused(ctx, slot, "the slot covers no open quantity")
        decision = self._decide(ctx, target, Decimal(str(stop_price)), loosen_reason)
        if decision.action is StopAction.PLACE:
            target.stop_price = decision.price
            self._cover(ctx, slot)
        elif decision.action is StopAction.REPLACE:
            # Replacing a resting stop depends on what the venue supports; until a
            # replacement path is available the resting stop stays where it is.
            decision = StopDecision(
                StopAction.REFUSED,
                target.stop_price,
                held_to_bound=decision.held_to_bound,
                reason="replacing a resting stop is not available on this venue",
            )
        self._log_decision(ctx, slot, decision)
        if decision.held_to_bound:
            s.log.warning(
                f"[{ctx.pair}] Slot {slot} stop held to the max_loss_pct bound "
                f"at {decision.price}",
                color=LogColor.YELLOW,
            )
        return decision

    # ---- venue events -----------------------------------------------------------

    def on_fill(self, ctx: PairContext, event: OrderFilled) -> None:
        """Account any fill: a part stop's fill shrinks its part, every fill moves the
        position-wide slot to the position the venue now reports."""
        s = self._strategy
        slots = ctx.protective_slots
        owner = slots.owner_of(event.client_order_id)
        if owner is not None and owner != POSITION_SLOT:
            slots.record_part_exit(owner, Decimal(str(event.last_qty)))
        order = s.cache.order(event.client_order_id)
        if owner is not None and (order is None or order.is_closed):
            slots.detach_order(event.client_order_id)
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        if positions:
            self._refresh_position(ctx, positions[0])

    def on_updated(self, ctx: PairContext, event: OrderUpdated) -> None:
        """Count a part stop the venue made larger than its part."""
        slots = ctx.protective_slots
        owner = slots.owner_of(event.client_order_id)
        if owner is None or owner == POSITION_SLOT:
            return
        placed = slots.placed_quantity(event.client_order_id)
        updated = Decimal(str(event.quantity))
        if placed is not None and updated > placed:
            slots.venue_enlargements += 1
            self._strategy.log.warning(
                f"[{ctx.pair}] The venue enlarged slot {owner}'s stop "
                f"{event.client_order_id} from {placed} to {updated}; if it triggers it "
                f"closes more than its part (enlargements so far: "
                f"{slots.venue_enlargements})",
                color=LogColor.YELLOW,
            )

    def on_canceled(self, ctx: PairContext, client_order_id: ClientOrderId) -> None:
        ctx.protective_slots.detach_order(client_order_id)

    def on_refused(self, ctx: PairContext, client_order_id: ClientOrderId, reason: str) -> bool:
        """Settle a rejected or denied slot order. Returns whether it was one.

        A refused slot stop is not a failed close: nothing else is cancelled and
        nothing is paused. The slot keeps its price and the next coverage check, after
        a cooldown, places what is missing again.
        """
        slots = ctx.protective_slots
        owner = slots.owner_of(client_order_id)
        if owner is None:
            return False
        slots.detach_order(client_order_id)
        slots.repair_deadline_ns = self._strategy.clock.timestamp_ns() + _REPAIR_COOLDOWN_NS
        self._strategy.log.error(
            f"[{ctx.pair}] Slot {owner} stop {client_order_id} was refused ({reason}); "
            "its other stops stay, coverage is restored after a cooldown",
            color=LogColor.RED,
        )
        return True

    def on_position_closed(self, ctx: PairContext) -> int:
        """The position is flat: cancel every slot order still open and retire the slots."""
        s = self._strategy
        cancelled = 0
        for order_id in ctx.protective_slots.order_ids():
            order = s.cache.order(order_id)
            if order is not None and order.is_open:
                s.cancel_order(order)
                cancelled += 1
        ctx.protective_slots.clear()
        return cancelled

    # ---- per bar ------------------------------------------------------------------

    def maintain(self, ctx: PairContext) -> None:
        """Forget orders that are done and restore any coverage that went missing."""
        s = self._strategy
        slots = ctx.protective_slots
        if slots.unreclaimed:
            return
        for order_id in slots.order_ids():
            order = s.cache.order(order_id)
            if order is None or order.is_closed:
                slots.detach_order(order_id)
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        if not positions:
            return
        self._refresh_position(ctx, positions[0])
        now_ns = s.clock.timestamp_ns()
        if now_ns < slots.repair_deadline_ns:
            return
        for slot in slots.all_slots():
            if slot.stop_price is None or slot.quantity <= self._covered(ctx, slot.name):
                continue
            slots.repair_deadline_ns = now_ns + _REPAIR_COOLDOWN_NS
            s.log.error(
                f"[{ctx.pair}] Slot {slot.name} coverage is short; placing the missing stop",
                color=LogColor.RED,
            )
            self._cover(ctx, slot.name)

    def mark_unreclaimed(self, ctx: PairContext) -> None:
        """A position survived a restart and its slot stops cannot be told apart yet.

        Fail closed: the venue's resting stops stay untouched, no slot stop is placed
        or moved, and new risk is paused until the position is handled by hand.
        """
        ctx.protective_slots.unreclaimed = True
        self._strategy.pause()
        self._strategy.log.error(
            f"[{ctx.pair}] An open position was found at start; strategy-priced stops "
            "are not reclaimed after a restart, so its resting stops are left as they are "
            "and new risk is paused",
            color=LogColor.RED,
        )

    # ---- internals ------------------------------------------------------------------

    def _refresh_position(self, ctx: PairContext, position: Position) -> None:
        slots = ctx.protective_slots
        quantity = Decimal(str(position.quantity))
        average = Decimal(str(position.avg_px_open)) if position.avg_px_open else Decimal("0")
        slots.record_position(quantity, average)
        for name in slots.cap_parts_to(quantity):
            self._strategy.log.warning(
                f"[{ctx.pair}] Slot {name} shrank to fit the position ({quantity})",
                color=LogColor.YELLOW,
            )

    def _is_long(self, ctx: PairContext) -> bool | None:
        positions = self._strategy.cache.positions_open(instrument_id=ctx.instrument_id)
        return positions[0].is_long if positions else None

    def _tick_size(self, ctx: PairContext) -> Decimal | None:
        instrument = self._strategy.cache.instrument(ctx.instrument_id)
        return Decimal(str(instrument.price_increment)) if instrument is not None else None

    def _decide(
        self,
        ctx: PairContext,
        slot: ProtectiveSlot,
        requested: Decimal,
        loosen_reason: str | None,
    ) -> StopDecision:
        is_long = self._is_long(ctx)
        tick_size = self._tick_size(ctx)
        if is_long is None or tick_size is None:
            return StopDecision(StopAction.REFUSED, slot.stop_price, reason="no open position")
        return decide_stop(
            current=slot.stop_price,
            requested=requested,
            average_entry=slot.average_entry,
            max_loss_pct=Decimal(str(self._strategy.config.risk.trade.max_loss_pct)),
            tick_size=tick_size,
            is_long=is_long,
            loosen_reason=loosen_reason,
        )

    def _initial_price(self, ctx: PairContext, slot: ProtectiveSlot) -> Decimal | None:
        """The price a slot is first protected at: the strategy's, else the bound."""
        s = self._strategy
        is_long = self._is_long(ctx)
        tick_size = self._tick_size(ctx)
        if is_long is None or tick_size is None:
            return None
        requested = s.protective_stop_price(ctx, slot.name, slot.average_entry)
        if requested is None:
            requested = outer_bound(
                slot.average_entry,
                Decimal(str(s.config.risk.trade.max_loss_pct)),
                tick_size,
                is_long=is_long,
            )
        decision = self._decide(ctx, slot, Decimal(str(requested)), None)
        if decision.action is not StopAction.PLACE:
            s.log.error(
                f"[{ctx.pair}] Slot {slot.name} initial stop {requested} is unusable "
                f"({decision.reason}); protecting at the max_loss_pct bound",
                color=LogColor.RED,
            )
            decision = self._decide(
                ctx,
                slot,
                outer_bound(
                    slot.average_entry,
                    Decimal(str(s.config.risk.trade.max_loss_pct)),
                    tick_size,
                    is_long=is_long,
                ),
                None,
            )
        elif decision.held_to_bound:
            s.log.warning(
                f"[{ctx.pair}] Slot {slot.name} initial stop {requested} is looser than the "
                f"max_loss_pct bound; placed at {decision.price}",
                color=LogColor.YELLOW,
            )
        return decision.price

    def _cover_once_settled(self, ctx: PairContext) -> None:
        """Check the position-wide stop's coverage shortly after this fill."""
        s = self._strategy
        name = f"protective-cover-{ctx.instrument_id}"
        if name in s.clock.timer_names():
            return

        def settled(_event: object) -> None:
            try:
                positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
                if not positions or ctx.protective_slots.unreclaimed:
                    return
                self._refresh_position(ctx, positions[0])
                self._cover(ctx, POSITION_SLOT)
            except Exception as exc:  # noqa: BLE001 — a timer callback must not stop the engine; the per-bar check retries
                s.log.error(
                    f"[{ctx.pair}] Position-wide stop coverage check failed: "
                    f"{type(exc).__name__}: {exc}",
                    color=LogColor.RED,
                )

        s.clock.set_time_alert_ns(name, s.clock.timestamp_ns() + _SETTLE_NS, callback=settled)

    def _covered(self, ctx: PairContext, name: str) -> Decimal:
        """Open quantity of the slot's orders, as the venue last reported it."""
        s = self._strategy
        covered = Decimal("0")
        for order_id in ctx.protective_slots.order_ids(name):
            order = s.cache.order(order_id)
            if order is not None and not order.is_closed:
                covered += Decimal(str(order.leaves_qty))
        return covered

    def _cover(self, ctx: PairContext, name: str) -> None:
        """Give slot ``name`` a price if it has none, then cover what is missing."""
        slot = ctx.protective_slots.slot(name)
        if slot is None or slot.quantity <= 0:
            return
        if slot.stop_price is None:
            slot.stop_price = self._initial_price(ctx, slot)
            if slot.stop_price is None:
                return
        missing = slot.quantity - self._covered(ctx, name)
        if missing > 0:
            self._place(ctx, name, missing, slot.stop_price)

    def _place(self, ctx: PairContext, name: str, quantity: Decimal, price: Decimal) -> None:
        """Place one stop for ``quantity`` of slot ``name`` at ``price``.

        A stop already through the market cannot rest; the slot's quantity leaves at
        the market instead, which is where the stop would have filled.
        """
        s = self._strategy
        instrument = s.cache.instrument(ctx.instrument_id)
        is_long = self._is_long(ctx)
        if instrument is None or is_long is None:
            return
        order_quantity = instrument.make_qty(quantity)
        if order_quantity.as_decimal() <= 0:
            s.log.warning(
                f"[{ctx.pair}] Slot {name} is missing {quantity}, below the size "
                "increment; nothing can be placed for it",
                color=LogColor.YELLOW,
            )
            return
        side = stop_side(is_long)
        tags = [make_signal_tag(ctx.active_signal_id)] if ctx.active_signal_id else None
        latest = s.cache.bar(ctx.bar_type)
        last = Decimal(str(latest.close)) if latest is not None else None
        through = last is not None and (price >= last if is_long else price <= last)
        if through:
            order = s.order_factory.market(
                instrument_id=ctx.instrument_id,
                order_side=side,
                quantity=order_quantity,
                reduce_only=read_order_form(s.cache, ctx.instrument_id, s.log.warning).reduce_only,
                tags=tags,
            )
        else:
            order = cast(StopLossSubmitter, ctx.sl_submitter).create_order_from_price(
                instrument_id=ctx.instrument_id,
                side=side,
                quantity=order_quantity,
                stop_price=price,
                tags=tags,
            )
            if order is None:
                return
        ctx.protective_slots.attach_order(name, order.client_order_id, order_quantity.as_decimal())
        if cast(bool | None, s.submit_order(order)) is False:
            ctx.protective_slots.detach_order(order.client_order_id)
            s.log.error(
                f"[{ctx.pair}] Slot {name} stop was refused locally before dispatch; "
                "coverage is restored after a cooldown",
                color=LogColor.RED,
            )
            return
        if through:
            s.log.warning(
                f"[{ctx.pair}] Slot {name} stop {price} is already through the market "
                f"({last}); {order_quantity} leaves at the market",
                color=LogColor.YELLOW,
            )
        else:
            s.log.info(
                f"[{ctx.pair}] Slot {name} stop {order.client_order_id}: {order_quantity} "
                f"at {price}",
                color=LogColor.RED,
            )

    def _refused(self, ctx: PairContext, slot: str, reason: str) -> StopDecision:
        decision = StopDecision(StopAction.REFUSED, None, reason=reason)
        self._log_decision(ctx, slot, decision)
        return decision

    def _log_decision(self, ctx: PairContext, slot: str, decision: StopDecision) -> None:
        s = self._strategy
        if decision.action is StopAction.REFUSED:
            s.log.warning(
                f"[{ctx.pair}] Slot {slot} stop request refused: {decision.reason}",
                color=LogColor.YELLOW,
            )
        elif decision.loosened:
            s.log.warning(
                f"[{ctx.pair}] Slot {slot} stop loosened to {decision.price}: "
                f"{decision.reason}",
                color=LogColor.YELLOW,
            )
