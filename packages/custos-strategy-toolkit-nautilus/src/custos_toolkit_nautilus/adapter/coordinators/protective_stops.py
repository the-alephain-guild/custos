"""Strategy-priced protective stops: placement, replacement, coverage and bookkeeping.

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

Moving a resting stop to a new price is a replacement: one new stop for the slot's
whole quantity goes out first, and the slot's old stops are cancelled once the
venue has accepted it, so the slot is covered throughout and the position-wide
slot's several stops become one. Only venues registered for this
(``adapter.protective_replacement``) are asked; elsewhere the request is refused and
the resting stop stays. While a replacement is on its way, the slot takes no other
order: a later request waits for it to finish, and only the latest one waits. A
refused new stop leaves the old one and its price as they were; an old stop that
will not cancel is asked again with a growing interval, never by a third order.

A part stop that the venue enlarges beyond its slot is counted and reported: such a
stop would close more than its part when it triggers. So is a part's stops closing
more than the part held, which happens when both its old and new stop fill.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, cast

from nautilus_trader.common import LogColor
from nautilus_trader.model import ClientOrderId, OmsType, Quantity

from custos_toolkit_nautilus.adapter.orders import StopLossSubmitter
from custos_toolkit_nautilus.adapter.protective_replacement import (
    VenueCapabilities,
    VenueKey,
    capabilities_for,
)
from custos_toolkit_nautilus.adapter.protective_slots import (
    POSITION_SLOT,
    ProtectiveSlot,
    Replacement,
    StopAction,
    StopDecision,
    decide_stop,
    outer_bound,
    stop_side,
    validate_slot_name,
)
from custos_toolkit_nautilus.adapter.signal_correlation import make_signal_tag
from custos_toolkit_nautilus.adapter.strategy_core import read_cash_account, read_order_form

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
# How long an old stop's cancel is given before it is sent again; doubles with every
# send up to the cap.
_CANCEL_RETRY_NS = 5_000_000_000
_CANCEL_RETRY_MAX_NS = 300_000_000_000


def slot_name_of(signal: Signal) -> str:
    """The slot an entry signal is made for; the position-wide slot when unnamed."""
    raw = signal.metadata.get(SLOT_METADATA_KEY) if signal.metadata else None
    if raw is None or raw == POSITION_SLOT:
        return POSITION_SLOT
    if not isinstance(raw, str):
        raise ValueError(f"{SLOT_METADATA_KEY} must be a string, got {type(raw).__name__}")
    return validate_slot_name(raw)


def _cancel_interval_ns(sends: int) -> int:
    return min(_CANCEL_RETRY_NS << max(sends - 1, 0), _CANCEL_RETRY_MAX_NS)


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
        requested = Decimal(str(stop_price))
        in_flight = slots.replacement(slot)
        if in_flight is not None:
            decision = self._queue(ctx, target, in_flight, requested, loosen_reason)
        else:
            decision = self._decide(ctx, target, target.stop_price, requested, loosen_reason)
            if decision.action is StopAction.PLACE:
                target.stop_price = decision.price
                self._cover(ctx, slot)
            elif decision.action is StopAction.REPLACE:
                decision = self._replace(ctx, target, decision)
        self._log_decision(ctx, slot, decision)
        if decision.held_to_bound and decision.action is not StopAction.REFUSED:
            s.log.warning(
                f"[{ctx.pair}] Slot {slot} stop held to the max_loss_pct bound at {decision.price}",
                color=LogColor.YELLOW,
            )
        return decision

    # ---- venue events -----------------------------------------------------------

    def on_accepted(self, ctx: PairContext, client_order_id: ClientOrderId) -> None:
        """The venue accepted an order: a replacing stop now takes over its slot."""
        slots = ctx.protective_slots
        name = slots.owner_of(client_order_id)
        if name is None:
            return
        replacement = slots.replacement(name)
        if replacement is not None and replacement.incoming == client_order_id:
            self._take_over(ctx, name, replacement)

    def on_fill(self, ctx: PairContext, event: OrderFilled) -> None:
        """Account any fill: a part stop's fill shrinks its part, every fill moves the
        position-wide slot to the position the venue now reports."""
        s = self._strategy
        slots = ctx.protective_slots
        owner = slots.owner_of(event.client_order_id)
        if owner is not None:
            replacement = slots.replacement(owner)
            if replacement is not None and replacement.incoming == event.client_order_id:
                # A fill is as good as an acceptance, whichever report came first.
                self._take_over(ctx, owner, replacement)
            if owner != POSITION_SLOT:
                self._account_part_exit(ctx, owner, Decimal(str(event.last_qty)))
        order = s.cache.order(event.client_order_id)
        if owner is not None and (order is None or order.is_closed):
            slots.detach_order(event.client_order_id)
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        if positions:
            self._refresh_position(ctx, positions[0])
        self._retire_orders_of_gone_parts(ctx)
        if owner is not None:
            self._settle_replacement(ctx, owner)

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
        slots = ctx.protective_slots
        owner = slots.owner_of(client_order_id)
        slots.detach_order(client_order_id)
        if owner is None:
            return
        replacement = slots.replacement(owner)
        if replacement is None:
            return
        if replacement.incoming == client_order_id:
            # The new stop is gone. Before it took over, the old ones still hold the slot
            # at its old price; after, whatever is missing is restored at the new price.
            slots.end_replacement(owner)
            self._strategy.log.warning(
                f"[{ctx.pair}] Slot {owner}'s replacing stop {client_order_id} was cancelled "
                f"{'after' if replacement.accepted else 'before'} it took over",
                color=LogColor.YELLOW,
            )
            self._run_queued(ctx, owner, replacement)
            return
        self._settle_replacement(ctx, owner)

    def on_refused(self, ctx: PairContext, client_order_id: ClientOrderId, reason: str) -> bool:
        """Settle a rejected or denied slot order. Returns whether it was one.

        A refused slot stop is not a failed close: nothing else is cancelled and
        nothing is paused. A refused replacing stop leaves the slot's old stops and
        price as they were. Any other refused slot stop is placed again by the next
        coverage check, after a cooldown.
        """
        s = self._strategy
        slots = ctx.protective_slots
        owner = slots.owner_of(client_order_id)
        if owner is None:
            return False
        slots.detach_order(client_order_id)
        replacement = slots.replacement(owner)
        if replacement is not None and replacement.incoming == client_order_id:
            slots.end_replacement(owner)
            s.log.error(
                f"[{ctx.pair}] Slot {owner}'s replacing stop {client_order_id} at "
                f"{replacement.price} was refused ({reason}); the resting stop stays",
                color=LogColor.RED,
            )
            self._run_queued(ctx, owner, replacement)
            return True
        slots.repair_deadline_ns = s.clock.timestamp_ns() + _REPAIR_COOLDOWN_NS
        s.log.error(
            f"[{ctx.pair}] Slot {owner} stop {client_order_id} was refused ({reason}); "
            "its other stops stay, coverage is restored after a cooldown",
            color=LogColor.RED,
        )
        return True

    def on_cancel_refused(
        self, ctx: PairContext, client_order_id: ClientOrderId, reason: str
    ) -> bool:
        """A cancel of a slot order was refused. Returns whether it was one.

        The order is asked again later -- by the replacement's back-off, or by the next
        sweep for orders of a part that is gone -- and nothing else is done meanwhile.
        """
        slots = ctx.protective_slots
        owner = slots.owner_of(client_order_id)
        if owner is None:
            return False
        slots.cancelling.discard(client_order_id)
        self._strategy.log.warning(
            f"[{ctx.pair}] Cancel of slot {owner}'s stop {client_order_id} was refused "
            f"({reason}); it is asked again later",
            color=LogColor.YELLOW,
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
        """Forget orders that are done, push replacements along, and restore any
        coverage that went missing."""
        s = self._strategy
        slots = ctx.protective_slots
        if slots.unreclaimed:
            return
        for order_id in slots.order_ids():
            order = s.cache.order(order_id)
            if order is None or order.is_closed:
                slots.detach_order(order_id)
        now_ns = s.clock.timestamp_ns()
        for name in slots.replacements():
            self._settle_replacement(ctx, name)
        for replacement in slots.replacements().values():
            if replacement.accepted and now_ns >= replacement.next_cancel_ns:
                self._cancel_retiring(ctx, replacement, resend=True)
        self._retire_orders_of_gone_parts(ctx)
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        if not positions:
            return
        self._refresh_position(ctx, positions[0])
        if now_ns < slots.repair_deadline_ns:
            return
        for slot in slots.all_slots():
            if slots.replacement(slot.name) is not None:
                continue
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

    # ---- replacement ----------------------------------------------------------------

    def _capabilities(self, ctx: PairContext) -> tuple[VenueCapabilities | None, str]:
        """What is registered for the venue this pair trades on, and how it was keyed."""
        s = self._strategy
        connector = str(s.config.trading.connector)
        declaration = s.run_declaration
        if declaration is None:
            return None, f"connector={connector} run=undeclared"
        cash = read_cash_account(s.cache, ctx.instrument_id, lambda _message: None)
        if cash is None:
            return None, f"connector={connector} account=unreadable"
        key = VenueKey(
            connector=connector,
            margin_account=not cash,
            hedging=s.config.oms_type == OmsType.HEDGING,
            environment=declaration.environment,
            use_reduce_only=declaration.use_reduce_only,
        )
        return capabilities_for(key), key.describe()

    def _replace(
        self, ctx: PairContext, target: ProtectiveSlot, decision: StopDecision
    ) -> StopDecision:
        """Start moving ``target``'s stop to ``decision.price``."""
        slots = ctx.protective_slots
        retiring = tuple(oid for oid in slots.order_ids(target.name) if self._is_live(oid))
        if not retiring:
            # Nothing rests to be replaced: the new price is simply placed.
            target.stop_price = decision.price
            self._cover(ctx, target.name)
            return decision
        capabilities, venue = self._capabilities(ctx)
        if capabilities is None or not capabilities.place_then_cancel:
            return self._held(
                target,
                decision,
                f"replacing a resting stop is not available on this venue ({venue})",
            )
        if decision.price is None:
            return self._held(target, decision, "the replacement carries no price")
        incoming = self._place(ctx, target.name, target.quantity, decision.price)
        if incoming is None:
            return self._held(target, decision, "the replacing stop could not be placed")
        slots.begin_replacement(
            target.name, Replacement(incoming=incoming, price=decision.price, retiring=retiring)
        )
        return decision

    def _queue(
        self,
        ctx: PairContext,
        target: ProtectiveSlot,
        in_flight: Replacement,
        requested: Decimal,
        loosen_reason: str | None,
    ) -> StopDecision:
        """A request while ``in_flight`` is on its way: judged against the price coming,
        kept as the latest if it would move it."""
        decision = self._decide(ctx, target, in_flight.price, requested, loosen_reason)
        if decision.action is StopAction.UNCHANGED:
            in_flight.queued = None
            return decision
        if decision.action is StopAction.REFUSED:
            return decision
        in_flight.queued = (requested, loosen_reason)
        return StopDecision(
            StopAction.QUEUED,
            decision.price,
            held_to_bound=decision.held_to_bound,
            loosened=decision.loosened,
            reason=f"waits for the replacement to {in_flight.price} on its way",
        )

    def _take_over(self, ctx: PairContext, name: str, replacement: Replacement) -> None:
        """The replacing stop is accepted: the slot carries its price, the old ones go."""
        if replacement.accepted:
            return
        replacement.accepted = True
        slot = ctx.protective_slots.slot(name)
        if slot is not None:
            slot.stop_price = replacement.price
        self._cancel_retiring(ctx, replacement, resend=False)
        self._settle_replacement(ctx, name)

    def _cancel_retiring(self, ctx: PairContext, replacement: Replacement, *, resend: bool) -> None:
        s = self._strategy
        slots = ctx.protective_slots
        sent = False
        for order_id in replacement.retiring:
            order = s.cache.order(order_id)
            if order is None or order.is_closed:
                continue
            if order_id in slots.cancelling and not resend:
                continue
            s.cancel_order(order)
            slots.cancelling.add(order_id)
            sent = True
        if sent:
            replacement.cancels_sent += 1
            replacement.next_cancel_ns = s.clock.timestamp_ns() + _cancel_interval_ns(
                replacement.cancels_sent
            )
            if replacement.cancels_sent > 1:
                s.log.warning(
                    f"[{ctx.pair}] Old stops still rest after a replacement; cancel sent "
                    f"again (attempt {replacement.cancels_sent})",
                    color=LogColor.YELLOW,
                )

    def _settle_replacement(self, ctx: PairContext, name: str) -> None:
        """Finish a replacement whose old stops are all gone, then run what waited."""
        slots = ctx.protective_slots
        replacement = slots.replacement(name)
        if replacement is None or not replacement.accepted:
            return
        if any(self._is_live(order_id) for order_id in replacement.retiring):
            return
        slots.end_replacement(name)
        self._cover(ctx, name)
        self._run_queued(ctx, name, replacement)

    def _run_queued(self, ctx: PairContext, name: str, replacement: Replacement) -> None:
        if replacement.queued is None or ctx.protective_slots.slot(name) is None:
            return
        price, loosen_reason = replacement.queued
        self.protect(ctx, price, slot=name, loosen_reason=loosen_reason)

    # ---- internals ------------------------------------------------------------------

    def _is_live(self, order_id: ClientOrderId) -> bool:
        order = self._strategy.cache.order(order_id)
        return order is not None and not order.is_closed

    def _account_part_exit(self, ctx: PairContext, name: str, quantity: Decimal) -> None:
        """A stop of part ``name`` filled ``quantity``; anything past the part is counted."""
        slots = ctx.protective_slots
        part = slots.slot(name)
        held = part.quantity if part is not None else Decimal("0")
        if quantity > held:
            slots.over_reductions += 1
            self._strategy.log.warning(
                f"[{ctx.pair}] A stop closed more than slot {name} held ({quantity} against "
                f"{held}); the rest of the position gave up {quantity - held} "
                f"(over-reductions so far: {slots.over_reductions})",
                color=LogColor.YELLOW,
            )
        if part is not None:
            slots.record_part_exit(name, quantity)

    def _retire_orders_of_gone_parts(self, ctx: PairContext) -> None:
        """Cancel what still rests for parts that no longer hold anything."""
        s = self._strategy
        slots = ctx.protective_slots
        for order_id in slots.order_ids():
            owner = slots.owner_of(order_id)
            if owner is None or owner == POSITION_SLOT or slots.slot(owner) is not None:
                continue
            slots.end_replacement(owner)
            order = s.cache.order(order_id)
            if order_id in slots.cancelling or order is None or order.is_closed:
                continue
            s.cancel_order(order)
            slots.cancelling.add(order_id)

    def _refresh_position(self, ctx: PairContext, position: Position) -> None:
        slots = ctx.protective_slots
        previous = slots.position.quantity
        quantity = Decimal(str(position.quantity))
        average = Decimal(str(position.avg_px_open)) if position.avg_px_open else Decimal("0")
        slots.record_position(quantity, average)
        for name in slots.cap_parts_to(quantity):
            self._strategy.log.warning(
                f"[{ctx.pair}] Slot {name} shrank to fit the position ({quantity})",
                color=LogColor.YELLOW,
            )
        if 0 < quantity < previous:
            self._check_oversize(ctx, quantity)

    def _check_oversize(self, ctx: PairContext, quantity: Decimal) -> None:
        """Say so when the position-wide stops now cover more than the position on a
        venue not shown to close only the position with them."""
        covered = self._covered(ctx, POSITION_SLOT)
        if covered <= quantity:
            return
        capabilities, venue = self._capabilities(ctx)
        if capabilities is not None and capabilities.oversize_stop_closes_to_position:
            return
        self._strategy.log.warning(
            f"[{ctx.pair}] The position-wide stops cover {covered}, more than the position "
            f"{quantity}; this venue ({venue}) is not shown to close only the position "
            "with them",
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
        current: Decimal | None,
        requested: Decimal,
        loosen_reason: str | None,
    ) -> StopDecision:
        is_long = self._is_long(ctx)
        tick_size = self._tick_size(ctx)
        if is_long is None or tick_size is None:
            return StopDecision(StopAction.REFUSED, current, reason="no open position")
        return decide_stop(
            current=current,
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
        decision = self._decide(ctx, slot, None, Decimal(str(requested)), None)
        if decision.action is not StopAction.PLACE:
            s.log.error(
                f"[{ctx.pair}] Slot {slot.name} initial stop {requested} is unusable "
                f"({decision.reason}); protecting at the max_loss_pct bound",
                color=LogColor.RED,
            )
            decision = self._decide(
                ctx,
                slot,
                None,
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
        """Give slot ``name`` a price if it has none, then cover what is missing.

        A slot being replaced is left alone: the replacing stop carries its whole
        quantity, and anything the slot grew by meanwhile is covered once it is done.
        """
        slots = ctx.protective_slots
        slot = slots.slot(name)
        if slot is None or slot.quantity <= 0 or slots.replacement(name) is not None:
            return
        if slot.stop_price is None:
            slot.stop_price = self._initial_price(ctx, slot)
            if slot.stop_price is None:
                return
        missing = slot.quantity - self._covered(ctx, name)
        if missing > 0:
            self._place(ctx, name, missing, slot.stop_price)

    def _place(
        self, ctx: PairContext, name: str, quantity: Decimal, price: Decimal
    ) -> ClientOrderId | None:
        """Place one stop for ``quantity`` of slot ``name`` at ``price``.

        A stop already through the market cannot rest; the slot's quantity leaves at
        the market instead, which is where the stop would have filled. Returns the
        order sent, or None when nothing went out.
        """
        s = self._strategy
        instrument = s.cache.instrument(ctx.instrument_id)
        is_long = self._is_long(ctx)
        if instrument is None or is_long is None:
            return None
        order_quantity = instrument.make_qty(quantity)
        if order_quantity.as_decimal() <= 0:
            s.log.warning(
                f"[{ctx.pair}] Slot {name} is missing {quantity}, below the size "
                "increment; nothing can be placed for it",
                color=LogColor.YELLOW,
            )
            return None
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
                return None
        order_id = cast(ClientOrderId, order.client_order_id)
        ctx.protective_slots.attach_order(name, order_id, order_quantity.as_decimal())
        if cast(bool | None, s.submit_order(order)) is False:
            ctx.protective_slots.detach_order(order_id)
            s.log.error(
                f"[{ctx.pair}] Slot {name} stop was refused locally before dispatch; "
                "coverage is restored after a cooldown",
                color=LogColor.RED,
            )
            return None
        if through:
            s.log.warning(
                f"[{ctx.pair}] Slot {name} stop {price} is already through the market "
                f"({last}); {order_quantity} leaves at the market",
                color=LogColor.YELLOW,
            )
        else:
            s.log.info(
                f"[{ctx.pair}] Slot {name} stop {order_id}: {order_quantity} at {price}",
                color=LogColor.RED,
            )
        return order_id

    def _held(self, target: ProtectiveSlot, decision: StopDecision, reason: str) -> StopDecision:
        """A request that would have moved the stop, refused: the resting one stays."""
        return StopDecision(
            StopAction.REFUSED,
            target.stop_price,
            held_to_bound=decision.held_to_bound,
            reason=reason,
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
                f"[{ctx.pair}] Slot {slot} stop loosened to {decision.price}: {decision.reason}",
                color=LogColor.YELLOW,
            )
