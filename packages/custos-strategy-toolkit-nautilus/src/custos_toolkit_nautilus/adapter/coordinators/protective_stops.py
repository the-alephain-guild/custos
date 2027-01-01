"""Strategy-priced protective stops: placement, replacement, coverage and bookkeeping.

Used in the ``strategy`` SL/TP mode, where the strategy prices its own exchange
stops through slots (``adapter.protective_slots``). The position-wide slot covers
the whole position; part slots cover what their own entries filled.

Coverage is counted from the venue's view of the orders, not from what was asked:
an order's open quantity is what it still protects, and an order being cancelled
protects nothing. When the position grows, the missing quantity is covered by one
more stop at the slot's price rather than by replacing the resting one, so growth
needs nothing from the venue beyond placing an order. A venue may resize resting
reduce-only orders to the position on its own (the simulated matching engine does),
and its report of that can arrive after the fill, so the position-wide stop's
coverage is checked once the fill has settled: a moment later rather than inside the
fill. A part slot's own stop is placed at once, so an add to a part is never without
a stop of its own meanwhile.

The outer bound is measured from what a slot's own entries cost. When an add for
the slot moves that average so that its resting stop is now looser than the bound,
the missing quantity goes out at the bound, and where the venue allows replacement
the whole slot is moved to it.

Moving a resting stop to a new price is a replacement: one new stop for the slot's
whole quantity goes out first, and the slot's old stops are cancelled once the
venue has accepted it, so the slot is covered throughout and the position-wide
slot's several stops become one. Only venues registered for this
(``adapter.protective_replacement``) are asked; elsewhere the request is refused and
the resting stop stays. While a replacement is on its way, the slot takes no other
order: a later request waits for it to finish, and only the latest one waits. A new
stop the venue does not accept in time is given up, and the old one stays. A refused
new stop leaves the old one and its price as they were; an old stop whose cancel is
refused is asked again with a growing interval, and one whose cancel goes
unanswered is queried, never answered by a third order.

A refused slot stop is placed again after a cooldown of its own slot. A stop the
venue refuses because it would trigger at once is not placed again: the slot's
quantity leaves at the market, where the stop would have filled. While the position-wide
stop is missing no new entry goes out and it is placed again by a timer too
(``coordinators.unprotected``); a part's stop refused several times in a row pauses new
risk.

An order no slot owns any more but that may still be live -- a stop of a part that is
gone, or anything open when the position went flat -- is cancelled and kept as
retired until the venue is done with it, so a late answer about it is still a slot
order's: a refusal of it is no failed close, and a fill of it is counted.

A fill of no slot order and not of the entry the strategy is waiting for (an entry left
resting over a restart, one its tracker had already let go of) is read by what it did to
the position: what it added is the position-wide slot's entry; one that took the position
through zero closes the old one's slots and opens new ones; one that does not add up
quarantines the instrument (``coordinators.slot_quarantine``). A quarantined instrument's
slots decide nothing, and every event of it is handled there.

A part stop that the venue enlarges beyond its slot is counted and reported: such a
stop would close more than its part when it triggers. So are slot stops closing more
than their slot held.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING, Concatenate, ParamSpec, TypeVar, cast

from nautilus_trader.common import LogColor
from nautilus_trader.model import ClientOrderId, OmsType, OrderSide, OrderType, Quantity

from custos_toolkit.risk.exchange_errors import is_stop_passed
from custos_toolkit_nautilus.adapter.coordinators.slot_quarantine import (
    GUARD,
    REPAIR_COOLDOWN_NS,
    SlotQuarantine,
    resting_orders,
)
from custos_toolkit_nautilus.adapter.coordinators.slot_recovery import SlotRecovery
from custos_toolkit_nautilus.adapter.orders import StopLossSubmitter
from custos_toolkit_nautilus.adapter.protective_judgement import (
    FillEffect,
    fill_effect,
    own_slot_orders,
)
from custos_toolkit_nautilus.adapter.protective_order_ids import (
    CYCLE_LIMIT,
    SEQUENCE_LIMIT,
    SlotOrderId,
    owner_token,
    parse_slot_order_id,
)
from custos_toolkit_nautilus.adapter.protective_replacement import (
    RunEnvironment,
    VenueCapabilities,
    VenueKey,
    capabilities_for,
)
from custos_toolkit_nautilus.adapter.protective_slots import (
    POSITION_SLOT,
    GuardSent,
    ProtectiveSlot,
    Replacement,
    StopAction,
    StopDecision,
    decide_stop,
    is_tighter,
    slot_outer_bound,
    stop_side,
    validate_slot_name,
)
from custos_toolkit_nautilus.adapter.signal_correlation import make_signal_tag
from custos_toolkit_nautilus.adapter.spot_inventory import read_dust
from custos_toolkit_nautilus.adapter.strategy_core import (
    BlockReason,
    order_only_reduces,
    read_cash_account,
    read_order_form,
)

if TYPE_CHECKING:
    from custos_toolkit.signals.types import Signal
    from nautilus_trader.model import OrderFilled, OrderUpdated

    from custos_toolkit_nautilus.adapter.pair_context import PairContext
    from custos_toolkit_nautilus.adapter.runtime_types import Order, Position
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy

SLOT_METADATA_KEY = "protective_slot"
# How long after a fill the position-wide stop's coverage is checked, so a venue's own
# resizing of resting reduce-only orders has been reported by then.
_SETTLE_NS = 1_000_000_000
# How long a replacing stop may go unaccepted before it is given up.
_REPLACE_TIMEOUT_NS = 30_000_000_000
# How long an old stop's cancel is given before it is sent again; doubles with every
# send up to the cap.
_CANCEL_RETRY_NS = 5_000_000_000
_CANCEL_RETRY_MAX_NS = 300_000_000_000
# Refusals of one slot's stops in a row before new risk is paused.
_REFUSALS_BEFORE_PAUSE = 3


_P = ParamSpec("_P")
_R = TypeVar("_R")


class _Held(Enum):
    """A replacing stop not sent because it could not be written ahead."""

    BACK = "held back"


def _in_event(
    method: Callable[Concatenate[ProtectiveStopCoordinator, _P], _R],
) -> Callable[Concatenate[ProtectiveStopCoordinator, _P], _R]:
    """Run ``method`` inside a checkpoint event; the outermost one commits."""

    @functools.wraps(method)
    def wrapper(self: ProtectiveStopCoordinator, /, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        with self._strategy._checkpoint.event():
            return method(self, *args, **kwargs)

    return wrapper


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
        # The highest cycle any instrument of this strategy has used or found. Client
        # order ids are unique across the whole strategy, and the id carries no
        # instrument, so no two instruments may share a cycle.
        self._cycle_floor = -1
        self.quarantine = SlotQuarantine(strategy, self)
        self.recovery = SlotRecovery(strategy, self)

    @property
    def cycle_floor(self) -> int:
        """The highest cycle any instrument of this strategy has used or found."""
        return self._cycle_floor

    def raise_cycle_floor(self, floor: int) -> None:
        """No new cycle of any instrument at or below ``floor``."""
        self._cycle_floor = max(self._cycle_floor, floor)

    # ---- entry side -------------------------------------------------------------

    @_in_event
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
        if self._quarantined(ctx):
            # The fill itself was counted, and what it added is guarded.
            self.quarantine.guard(ctx)
            return
        slots = ctx.protective_slots
        if slots.unreclaimed:
            s.log.error(
                f"[{ctx.pair}] An entry filled while slot stops are not reclaimed after "
                "the restart; no slot stop is placed for it",
                color=LogColor.RED,
            )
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
        filled = Decimal(str(quantity))
        price = Decimal(str(fill_price))
        slots.see_price(price, s.clock.timestamp_ns())
        self._refresh_position(ctx, position)
        if name != POSITION_SLOT:
            slots.record_part_fill(name, filled, price)
            self._cover(ctx, name)
        else:
            slots.record_position_fill(filled, price)
        if slots.position.stop_price is None:
            self._cover(ctx, POSITION_SLOT)
        else:
            self._cover_once_settled(ctx)

    # ---- the strategy's request -------------------------------------------------

    @_in_event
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
        if self._quarantined(ctx):
            return self._refused(ctx, slot, "the instrument is quarantined")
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

    @_in_event
    def on_accepted(self, ctx: PairContext, client_order_id: ClientOrderId) -> None:
        """The venue accepted an order: a replacing stop now takes over its slot."""
        if self._quarantined(ctx):
            self.quarantine.on_accepted(ctx, client_order_id)
            return
        slots = ctx.protective_slots
        if slots.is_done(client_order_id):
            return
        if slots.retired_from(client_order_id) is not None:
            # Accepted after its slot let go of it: it must not stay.
            self._cancel(ctx, client_order_id)
            return
        name = slots.owner_of(client_order_id)
        if name is None:
            return
        slots.refusals.pop(name, None)
        replacement = slots.replacement(name)
        if replacement is not None and replacement.incoming == client_order_id:
            self._take_over(ctx, name, replacement)

    @_in_event
    def on_fill(self, ctx: PairContext, event: OrderFilled) -> None:
        """Account any fill: a part stop's fill shrinks its part, every fill moves the
        position-wide slot to the position the venue now reports."""
        s = self._strategy
        slots = ctx.protective_slots
        fill_price = Decimal(str(event.last_px))
        slots.see_price(fill_price, int(event.ts_event))
        quantity = Decimal(str(event.last_qty))
        before, was_long = slots.held_signed, slots.held_long
        # The engine applied the fill to the position before reporting it.
        held = s.cache.positions_open(instrument_id=ctx.instrument_id)
        slots.track_fill(
            is_long=held[0].is_long if held else None,
            quantity_after=Decimal(str(held[0].quantity)) if held else Decimal("0"),
            price=fill_price,
        )
        if was_long is not None and slots.held_long is not was_long:
            s._checkpoint.position_ended(ctx)
        if self._quarantined(ctx):
            self.quarantine.on_fill(ctx, event)
            return
        retired_from = slots.retired_from(event.client_order_id)
        owner = slots.owner_of(event.client_order_id)
        # The fill is accounted first, so whatever is covered next sees the slot as
        # this fill left it.
        if retired_from is not None:
            self._count_over_reduction(ctx, retired_from, quantity, Decimal("0"))
        elif owner is not None and owner != POSITION_SLOT:
            self._account_part_exit(ctx, owner, quantity)
        order = s.cache.order(event.client_order_id)
        if (owner is not None or retired_from is not None) and (order is None or order.is_closed):
            slots.detach_order(event.client_order_id)
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        if positions:
            self._refresh_position(ctx, positions[0])
        self._retire_orders_of_gone_parts(ctx)
        if owner is None:
            if retired_from is None and self._unexplained(ctx, event.client_order_id):
                self._account_unexplained(ctx, event, before)
            return
        replacement = slots.replacement(owner)
        if replacement is not None and replacement.incoming == event.client_order_id:
            # A fill is as good as an acceptance, whichever report came first.
            self._take_over(ctx, owner, replacement)
        else:
            self._settle_replacement(ctx, owner)

    def _unexplained(self, ctx: PairContext, client_order_id: ClientOrderId) -> bool:
        """Whether nothing says what an order that filled was for. Slots not taken back
        after a restart explain nothing, and nothing is done for them."""
        slots = ctx.protective_slots
        return not (
            slots.unreclaimed
            or slots.is_done(client_order_id)
            or ctx.order_tracker.entry_order_id == client_order_id
        )

    def _account_unexplained(self, ctx: PairContext, event: OrderFilled, before: Decimal) -> None:
        """Account a fill by what it did to the position (``fill_effect``)."""
        s = self._strategy
        slots = ctx.protective_slots
        price = Decimal(str(event.last_px))
        quantity = Decimal(str(event.last_qty))
        filled = quantity if event.order_side == OrderSide.BUY else -quantity
        after = slots.held_signed
        effect = fill_effect(before, filled, after)
        if effect in (FillEffect.REDUCED, FillEffect.CLOSED):
            return
        if effect is FillEffect.UNCLEAR:
            s._checkpoint.quarantine(
                ctx,
                f"a fill of {event.client_order_id} that nothing explains does not add up "
                f"({before} and {filled} are not {after})",
                found=own_slot_orders(resting_orders(s, ctx), owner_token(str(s.strategy_id))),
            )
            return
        s.log.warning(
            f"[{ctx.pair}] A fill of {event.client_order_id} that nothing explains took the "
            f"position from {before} to {after}; what it opened is the position-wide slot's",
            color=LogColor.YELLOW,
        )
        if effect is FillEffect.TURNED:
            self._cancel_all_slots(ctx)
            slots.track_fill(is_long=after > 0, quantity_after=abs(after), price=price)
            slots.close_settled = True
            self._refresh_position(ctx, s.cache.positions_open(instrument_id=ctx.instrument_id)[0])
            quantity = abs(after)
        slots.record_position_fill(quantity, price)
        if slots.position.stop_price is None:
            self._cover(ctx, POSITION_SLOT)
        else:
            self._cover_once_settled(ctx)

    @_in_event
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

    @_in_event
    def on_canceled(self, ctx: PairContext, client_order_id: ClientOrderId) -> None:
        if self._quarantined(ctx):
            self.quarantine.on_canceled(ctx, client_order_id)
            return
        slots = ctx.protective_slots
        owner = slots.owner_of(client_order_id)
        slots.detach_order(client_order_id)
        if owner is None:
            return
        replacement = slots.replacement(owner)
        if replacement is None:
            return
        if replacement.incoming == client_order_id:
            self._abandon_replacement(
                ctx,
                owner,
                replacement,
                f"its replacing stop {client_order_id} was cancelled "
                f"{'after' if replacement.accepted else 'before'} it took over",
            )
            self._run_queued(ctx, owner, replacement)
            return
        self._settle_replacement(ctx, owner)

    @_in_event
    def on_refused(self, ctx: PairContext, client_order_id: ClientOrderId, reason: str) -> bool:
        """Settle a rejected or denied slot order. Returns whether it was one.

        A refused slot stop is not a failed close: nothing else is cancelled. A refused
        replacing stop leaves the slot's old stops and price as they were. Any other
        refused slot stop is placed again by the next coverage check, after its slot's
        cooldown -- unless the venue refused it for triggering at once, when the slot's
        quantity leaves at the market instead. A slot refused several times in a row
        pauses new risk.
        """
        if self._quarantined(ctx):
            return self.quarantine.on_refused(
                ctx, client_order_id, reason=reason, at_once=is_stop_passed(reason)
            )
        s = self._strategy
        slots = ctx.protective_slots
        if slots.is_done(client_order_id):
            return True
        retired_from = slots.retired_from(client_order_id)
        if retired_from is not None:
            slots.detach_order(client_order_id)
            s.log.info(
                f"[{ctx.pair}] A retired stop of slot {retired_from} was refused ({reason}); "
                "nothing depended on it"
            )
            return True
        owner = slots.owner_of(client_order_id)
        if owner is None:
            return False
        slots.detach_order(client_order_id)
        replacement = slots.replacement(owner)
        replacing = replacement is not None and replacement.incoming == client_order_id
        if replacement is not None and replacing:
            slots.end_replacement(owner)
            s.log.error(
                f"[{ctx.pair}] Slot {owner}'s replacing stop {client_order_id} at "
                f"{replacement.price} was refused ({reason}); the resting stop stays",
                color=LogColor.RED,
            )
        if owner == POSITION_SLOT and not replacing:
            s._unprotected.refused(ctx, reason)
        if is_stop_passed(reason):
            self._exit_at_market(ctx, owner, reason)
            return True
        if replacing and replacement is not None:
            self._run_queued(ctx, owner, replacement)
            return True
        refusals = slots.refusals.get(owner, 0) + 1
        slots.refusals[owner] = refusals
        slots.repair_deadlines[owner] = s._shutdown_repair.cooldown_until(
            ctx.instrument_id, s.clock.timestamp_ns() + REPAIR_COOLDOWN_NS
        )
        s.log.error(
            f"[{ctx.pair}] Slot {owner} stop {client_order_id} was refused ({reason}); "
            f"its other stops stay, coverage is restored after a cooldown "
            f"(refusals in a row: {refusals})",
            color=LogColor.RED,
        )
        # Without the position-wide stop only new entries wait (``coordinators.unprotected``).
        if owner != POSITION_SLOT and refusals >= _REFUSALS_BEFORE_PAUSE:
            s.pause(BlockReason.REJECTIONS, ctx.instrument_id)
            s.log.error(
                f"[{ctx.pair}] Slot {owner}'s stops were refused {refusals} times in a row; "
                "new risk is paused until the position is looked at",
                color=LogColor.RED,
            )
        return True

    def on_withheld(self, ctx: PairContext, client_order_id: ClientOrderId) -> None:
        """A slot order was refused at the strategy's own ``submit_order`` and never goes
        out. Whoever sent it knows already, unless a runner's order gate had taken it to send
        on later; then its slot, or the quarantined position, still counts on it."""
        slots = ctx.protective_slots
        if client_order_id not in slots.tracked_order_ids():
            return
        owner = slots.owner_of(client_order_id)
        if slots.is_guard(client_order_id):
            slots.repair_deadlines[GUARD] = self._strategy._shutdown_repair.cooldown_until(
                ctx.instrument_id, self._strategy.clock.timestamp_ns() + REPAIR_COOLDOWN_NS
            )
        slots.detach_order(client_order_id)
        if owner is None:
            return
        replacement = slots.replacement(owner)
        if replacement is not None and replacement.incoming == client_order_id:
            slots.end_replacement(owner)

    @_in_event
    def on_cancel_refused(
        self, ctx: PairContext, client_order_id: ClientOrderId, reason: str
    ) -> bool:
        """A cancel of a slot order was refused. Returns whether it was one.

        The order is asked again later -- by the replacement's back-off, or by the
        per-bar sweep of retired orders -- and nothing else is done meanwhile.
        """
        slots = ctx.protective_slots
        owner = slots.owner_of(client_order_id) or slots.retired_from(client_order_id)
        if owner is None:
            return slots.is_done(client_order_id) or slots.is_guard(client_order_id)
        self._strategy.log.warning(
            f"[{ctx.pair}] Cancel of slot {owner}'s stop {client_order_id} was refused "
            f"({reason}); it is asked again later",
            color=LogColor.YELLOW,
        )
        return True

    @_in_event
    def on_position_closed(self, ctx: PairContext) -> int:
        """The position is flat: cancel every slot order not yet done and retire the slots.

        The venue closed the position, so these cancels go out even while the checkpoint
        cannot be written: a stop left resting protects nothing."""
        slots = ctx.protective_slots
        settled, slots.close_settled = slots.close_settled, False
        if settled and self._strategy.cache.positions_open(instrument_id=ctx.instrument_id):
            return 0
        self._strategy._checkpoint.position_ended(ctx)
        if self._quarantined(ctx):
            return self.quarantine.on_position_closed(ctx)
        return self._cancel_all_slots(ctx)

    def _cancel_all_slots(self, ctx: PairContext) -> int:
        """Cancel every slot order not yet done and retire the slots, as part of a close
        the venue reported."""
        slots = ctx.protective_slots
        cancelled = 0
        order_ids = slots.order_ids()
        with self._strategy._checkpoint.cancels_exempt(ctx.instrument_id, order_ids):
            for order_id in order_ids:
                if self._is_live(order_id):
                    slots.retire_order(order_id)
                    self._cancel(ctx, order_id)
                    cancelled += 1
        slots.clear()
        return cancelled

    # ---- per bar ------------------------------------------------------------------

    @_in_event
    def maintain(self, ctx: PairContext) -> None:
        """Forget orders that are done, push replacements and retired orders along, and
        restore any coverage that went missing."""
        if self._quarantined(ctx):
            self.quarantine.maintain(ctx)
            return
        s = self._strategy
        slots = ctx.protective_slots
        for order_id in [*slots.retired_ids(), *slots.superseded]:
            if not self._is_live(order_id):
                slots.detach_order(order_id)
            else:
                self._chase(ctx, order_id)
        if slots.unreclaimed:
            return
        for order_id in slots.order_ids():
            if not self._is_live(order_id):
                slots.detach_order(order_id)
        now_ns = s.clock.timestamp_ns()
        for name, replacement in slots.replacements().items():
            self._push_replacement(ctx, name, replacement, now_ns)
        self._retire_orders_of_gone_parts(ctx)
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        if not positions:
            return
        self._refresh_position(ctx, positions[0])
        for slot in slots.all_slots():
            if slots.replacement(slot.name) is not None:
                continue
            if now_ns < slots.repair_deadline(slot.name):
                continue
            if slot.stop_price is None or slot.quantity <= self._covered(ctx, slot.name):
                continue
            slots.repair_deadlines[slot.name] = s._shutdown_repair.cooldown_until(
                ctx.instrument_id, now_ns + REPAIR_COOLDOWN_NS
            )
            s.log.error(
                f"[{ctx.pair}] Slot {slot.name} coverage is short; placing the missing stop",
                color=LogColor.RED,
            )
            self._cover(ctx, slot.name)

    @_in_event
    def cover_after_flatten(self, ctx: PairContext) -> None:
        """The runner's flatten ended with the position perhaps still there: go on from what
        rests now. The runner has cancelled the slots' orders, so one with a cancel under way
        covers nothing, a replacement caught half way is over, and what was refused earlier
        holds nothing back."""
        s = self._strategy
        slots = ctx.protective_slots
        slots.repair_deadlines.clear()
        if not self._quarantined(ctx):
            for name, replacement in slots.replacements().items():
                slots.end_replacement(name)
                if not replacement.accepted:
                    slots.retire_order(replacement.incoming)
                    self._cancel(ctx, replacement.incoming, abandoning=True)
            for order_id in slots.order_ids():
                order = s.cache.order(order_id)
                if order is not None and order.is_pending_cancel:
                    slots.retire_order(order_id)
        self.maintain(ctx)

    @_in_event
    def reclaim(self, ctx: PairContext, position: Position) -> None:
        """A position survived a restart: take its slot stops back from their ids.

        Only the client order id survives a cache rebuilt from the venue, so it is
        what says which slot of which position an order belongs to
        (``adapter.protective_order_ids``). The newest position found is the one
        open now; stops left over from an earlier one are cancelled. Where the venue
        replaces, the newest stop's price is the slot's, and older stops at another
        price are what a replacement was taking over from when the process stopped:
        the replacement is finished. Where it does not, a slot never moved its stop,
        so every stop counts and the first one's price is the slot's. A part's
        quantity is what its stops still cover.

        What a slot's entries cost is not on the venue, and the position's average
        still counts parts that have left. So every slot keeps the price its stop
        rested at as its bound: it may tighten but not loosen, and an add after the
        restart is bounded from that price (``slot_outer_bound``).

        Anything it cannot account for fails closed (``mark_unreclaimed``): a
        reduce-only order on the protective side whose id is not this strategy's
        slot order, a slot order that is not a resting stop or has no trigger price,
        no position-wide stop for the position, or ids with no successor left. All of
        it is checked before anything is taken back or cancelled.
        """
        s = self._strategy
        slots = ctx.protective_slots
        # The venue says how much is held, not what it cost.
        slots.restore_held(
            is_long=position.is_long, quantity=Decimal(str(position.quantity)), average=None
        )
        owner = owner_token(str(s.strategy_id))
        side = stop_side(position.is_long)
        cash_account = read_cash_account(s.cache, ctx.instrument_id, s.log.warning)
        strategy_id = s.strategy_id if cash_account else None
        ours: list[tuple[SlotOrderId, Order]] = []
        unknown: list[str] = []
        for order in s.cache.orders_open(instrument_id=ctx.instrument_id):
            if order.side != side or not order_only_reduces(
                order, cash_account=cash_account, strategy_id=strategy_id
            ):
                continue
            parsed = parse_slot_order_id(str(order.client_order_id))
            if parsed is None or parsed.owner != owner:
                unknown.append(str(order.client_order_id))
            elif order.order_type != OrderType.STOP_MARKET:
                unknown.append(f"{order.client_order_id} ({order.order_type.name})")
            elif order.trigger_price is None:
                unknown.append(f"{order.client_order_id} (no trigger price)")
            else:
                ours.append((parsed, order))
        if unknown:
            self.mark_unreclaimed(
                ctx, f"protective orders that are not its slot stops rest: {', '.join(unknown)}"
            )
            return
        if not ours:
            self.mark_unreclaimed(ctx, "no slot stop rests for it")
            return
        current = max(parsed.cycle for parsed, _ in ours)
        stale = [order for parsed, order in ours if parsed.cycle != current]
        by_slot: dict[str, list[tuple[SlotOrderId, Order]]] = {}
        for parsed, order in sorted(ours, key=lambda pair: pair[0].sequence):
            if parsed.cycle == current:
                by_slot.setdefault(parsed.slot, []).append((parsed, order))
        if POSITION_SLOT not in by_slot:
            self.mark_unreclaimed(ctx, "its position-wide stop is gone")
            return
        next_sequence = max(p.sequence for p, _ in ours if p.cycle == current) + 1
        if next_sequence >= SEQUENCE_LIMIT or current + 1 >= CYCLE_LIMIT:
            self.mark_unreclaimed(ctx, "its slot orders leave no id for the next one")
            return

        slots.adopt_cycle(current, next_sequence)
        self._cycle_floor = max(self._cycle_floor, *(p.cycle for p, _ in ours))
        capabilities, _venue = self._capabilities(ctx)
        replaces = capabilities is not None and capabilities.place_then_cancel
        superseding: dict[str, tuple[ClientOrderId, Decimal, tuple[ClientOrderId, ...]]] = {}
        for name, found in by_slot.items():
            # Where the venue replaces, two prices in one slot are a replacement the
            # restart interrupted, and the newest is the slot's. Elsewhere a slot never
            # moves its stop; a second price is quantity an add covered at a tighter
            # bound, so every stop counts and the first one's price is the slot's.
            newest = found[-1][1] if replaces else found[0][1]
            price = Decimal(str(newest.trigger_price))
            kept = [o for _, o in found if not replaces or Decimal(str(o.trigger_price)) == price]
            older = tuple(o.client_order_id for _, o in found if o not in kept)
            if name == POSITION_SLOT:
                slots.position.stop_price = price
            else:
                covered = sum((Decimal(str(o.leaves_qty)) for o in kept), Decimal("0"))
                slots.restore_part(name, covered, price)
            for _, order in found:
                slots.attach_order(name, order.client_order_id, Decimal(str(order.quantity)))
            if older:
                superseding[name] = (newest.client_order_id, price, older)
        # The position's average counts entries of parts that have since left, so it
        # does not stand in for the position-wide slot's own.
        quantity = Decimal(str(position.quantity))
        parts = sum((part.quantity for part in slots.parts.values()), Decimal("0"))
        slots.position.carried_bound = slots.position.stop_price
        slots.position.carried_quantity = max(quantity - parts, Decimal("0"))
        self._refresh_position(ctx, position)
        self._check_oversize(ctx, quantity)
        for order in stale:
            order_id = order.client_order_id
            slots.attach_order(POSITION_SLOT, order_id, Decimal(str(order.quantity)))
            slots.retire_order(order_id)
            self._cancel(ctx, order_id)
        now_ns = s.clock.timestamp_ns()
        for name, (incoming, price, older) in superseding.items():
            replacement = Replacement(
                incoming=incoming, price=price, retiring=older, started_ns=now_ns
            )
            slots.begin_replacement(name, replacement)
            self._take_over(ctx, name, replacement)
        s.log.warning(
            f"[{ctx.pair}] Reclaimed slot stops after the restart: "
            + ", ".join(
                f"{slot.name} at {slot.stop_price} for {slot.quantity}"
                for slot in slots.all_slots()
            )
            + f"; {len(stale)} left from an earlier position cancelled, "
            + f"{sum(len(o) for _, _, o in superseding.values())} replaced stops cancelled",
            color=LogColor.YELLOW,
        )
        for slot in slots.all_slots():
            self._cover(ctx, slot.name)

    def mark_unreclaimed(self, ctx: PairContext, reason: str) -> None:
        """A position survived a restart and its slot stops cannot be accounted for.

        Fail closed: the venue's resting stops stay untouched, no slot stop is placed
        or moved, and new risk is paused until the position is handled by hand.
        """
        ctx.protective_slots.unreclaimed = True
        self._strategy.pause(BlockReason.UNRECLAIMED, ctx.instrument_id, reason)
        self._strategy.log.error(
            f"[{ctx.pair}] An open position was found at start and its slot stops cannot "
            f"be reclaimed ({reason}); its resting stops are left as they are and new "
            "risk is paused",
            color=LogColor.RED,
        )

    def _quarantined(self, ctx: PairContext) -> bool:
        return self._strategy._checkpoint.is_quarantined(ctx)

    def open_position(self, ctx: PairContext) -> Position | None:
        """The position held; None also for one too small to be sold, which no stop can
        protect."""
        s = self._strategy
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        position: Position | None = positions[0] if positions else None
        if position is None or position.is_closed:
            return None
        latest = s.cache.bar(ctx.bar_type)
        price = None if latest is None else Decimal(str(latest.close))
        quantity = Decimal(str(position.quantity))
        if read_dust(s.cache, ctx.instrument_id, quantity, price, s.log.warning) is not None:
            return None
        return position

    # ---- replacement ----------------------------------------------------------------

    def _capabilities(self, ctx: PairContext) -> tuple[VenueCapabilities | None, str]:
        """What is registered for the venue this pair trades on, and how it was keyed."""
        s = self._strategy
        connector = str(s.config.trading.connector)
        declaration = s.run_declaration
        if declaration is None:
            return None, f"connector={connector} run=undeclared"
        environment = declaration.environment
        if (
            environment in (RunEnvironment.TESTNET, RunEnvironment.LIVE)
            and s.checkpoint_directory is None
        ):
            # What a replacement leaves on the way can only be told apart after a restart
            # by the checkpoint.
            return None, f"connector={connector} run={environment.value} checkpoint=none"
        cash = read_cash_account(s.cache, ctx.instrument_id, lambda _message: None)
        if cash is None:
            return None, f"connector={connector} account=unreadable"
        key = VenueKey(
            connector=connector,
            margin_account=not cash,
            hedging=s.config.oms_type == OmsType.HEDGING,
            environment=environment,
            use_reduce_only=declaration.use_reduce_only,
        )
        return capabilities_for(key), key.describe()

    def _replace(
        self, ctx: PairContext, target: ProtectiveSlot, decision: StopDecision
    ) -> StopDecision:
        """Start moving ``target``'s stop to ``decision.price``."""
        if decision.price is None:
            return self._held(target, decision, "the replacement carries no price")
        retiring = self._live_orders(ctx, target.name)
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
        started = self._start_replacement(ctx, target, decision.price, retiring)
        if started is _Held.BACK:
            return self._held(
                target, decision, "the replacing stop could not be written to the checkpoint"
            )
        if started is None:
            return self._held(target, decision, "the replacing stop could not be placed")
        return decision

    def _start_replacement(
        self,
        ctx: PairContext,
        target: ProtectiveSlot,
        price: Decimal,
        retiring: tuple[ClientOrderId, ...],
    ) -> ClientOrderId | _Held | None:
        return self._send(ctx, target.name, target.quantity, price, replacing=retiring)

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
        slots = ctx.protective_slots
        slot = slots.slot(name)
        if slot is not None:
            slot.stop_price = replacement.price
        slots.superseded.update(oid for oid in replacement.retiring if slots.owner_of(oid))
        self._cancel_retiring(ctx, name, replacement)
        self._settle_replacement(ctx, name)

    def _cancel_retiring(self, ctx: PairContext, name: str, replacement: Replacement) -> None:
        """Send a cancel for every old stop still resting, and arm the next attempt.

        An old stop whose cancel is still unanswered cannot be asked again (the engine
        ignores a second cancel of an order pending one); the venue is asked for its
        state instead.
        """
        s = self._strategy
        sent = False
        still_live = False
        to_cancel: list[Order] = []
        for order_id in replacement.retiring:
            order = s.cache.order(order_id)
            if order is None or order.is_closed:
                continue
            still_live = True
            if order.is_pending_cancel:
                if replacement.cancels_sent > 0:
                    s.query_order(order)
                continue
            to_cancel.append(order)
        if to_cancel and s._checkpoint.note_cancel(
            ctx, [order.client_order_id for order in to_cancel]
        ):
            for order in to_cancel:
                self._send_written_cancel(order)
            sent = True
        if sent:
            replacement.cancels_sent += 1
            if replacement.cancels_sent > 1:
                s.log.warning(
                    f"[{ctx.pair}] Slot {name}'s old stops still rest after a replacement; "
                    f"cancel sent again (attempt {replacement.cancels_sent})",
                    color=LogColor.YELLOW,
                )
        if still_live:
            interval = _cancel_interval_ns(max(replacement.cancels_sent, 1))
            replacement.next_cancel_ns = s.clock.timestamp_ns() + interval
            self._arm(
                ctx,
                f"protective-cancel-{replacement.incoming}-{replacement.cancels_sent}",
                replacement.next_cancel_ns,
                lambda: self._retry_cancels(ctx, name, replacement),
            )

    def _retry_cancels(self, ctx: PairContext, name: str, replacement: Replacement) -> None:
        if self._quarantined(ctx):
            return
        if ctx.protective_slots.replacement(name) is not replacement or not replacement.accepted:
            return
        if self._strategy.clock.timestamp_ns() < replacement.next_cancel_ns:
            return
        self._cancel_retiring(ctx, name, replacement)

    def _push_replacement(
        self, ctx: PairContext, name: str, replacement: Replacement, now_ns: int
    ) -> None:
        """Per-bar backstop for a replacement whose events or timers went missing."""
        if not self._is_live(replacement.incoming):
            filled = self._filled(replacement.incoming)
            if replacement.accepted or filled:
                self._settle_replacement(ctx, name)
                if ctx.protective_slots.replacement(name) is replacement and not self._is_live(
                    replacement.incoming
                ):
                    # The new stop is done (filled through or gone) and old ones are
                    # being cancelled; the slot is settled on what is left.
                    self._cancel_retiring(ctx, name, replacement)
                return
            self._abandon_replacement(
                ctx, name, replacement, "its replacing stop ended without being accepted"
            )
            return
        if not replacement.accepted:
            if now_ns - replacement.started_ns >= _REPLACE_TIMEOUT_NS:
                self._time_out(ctx, name, replacement.incoming)
            return
        if now_ns >= replacement.next_cancel_ns:
            self._cancel_retiring(ctx, name, replacement)

    def _time_out(self, ctx: PairContext, name: str, incoming: ClientOrderId) -> None:
        """A replacing stop not accepted in time is given up; the old one stays."""
        if self._quarantined(ctx):
            return
        slots = ctx.protective_slots
        replacement = slots.replacement(name)
        if replacement is None or replacement.incoming != incoming or replacement.accepted:
            return
        slots.retire_order(incoming)
        self._cancel(ctx, incoming, abandoning=True)
        self._abandon_replacement(
            ctx,
            name,
            replacement,
            f"its replacing stop {incoming} was not accepted within "
            f"{_REPLACE_TIMEOUT_NS // 1_000_000_000}s; the resting stop stays"
            + ("; the request waiting behind it is dropped" if replacement.queued else ""),
        )

    def _abandon_replacement(
        self, ctx: PairContext, name: str, replacement: Replacement, why: str
    ) -> None:
        """End ``replacement`` without it completing, and cover what is missing."""
        ctx.protective_slots.end_replacement(name)
        self._strategy.log.warning(
            f"[{ctx.pair}] Slot {name} replacement ended: {why}", color=LogColor.YELLOW
        )
        self._cover(ctx, name)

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

    def _filled(self, order_id: ClientOrderId) -> bool:
        order = self._strategy.cache.order(order_id)
        return order is not None and Decimal(str(order.filled_qty)) > 0

    def _live_orders(self, ctx: PairContext, name: str) -> tuple[ClientOrderId, ...]:
        slots = ctx.protective_slots
        return tuple(
            oid
            for oid in slots.order_ids(name)
            if oid not in slots.superseded and self._is_live(oid)
        )

    def _cancel(
        self, ctx: PairContext, order_id: ClientOrderId, *, abandoning: bool = False
    ) -> None:
        """Cancel ``order_id`` unless it is done or a cancel for it is still unanswered.

        The cancel is written to the checkpoint first (with the replacement it ends,
        when ``abandoning``); if that cannot be written, it is not sent.
        """
        s = self._strategy
        order = s.cache.order(order_id)
        if order is None or order.is_closed or order.is_pending_cancel:
            return
        if not s._checkpoint.note_cancel(
            ctx, [order_id], abandoning=order_id if abandoning else None
        ):
            return
        self._send_written_cancel(order)

    def _send_written_cancel(self, order: Order) -> None:
        """Send a cancel ``note_cancel`` has just let go, on that one write."""
        s = self._strategy
        with s._checkpoint.cancel_written(order.client_order_id):
            s.cancel_order(order)

    def _chase(self, ctx: PairContext, order_id: ClientOrderId) -> None:
        """Push an order that should be gone: cancel it again, or, while a cancel for
        it is still unanswered (a second cancel would be ignored), ask the venue."""
        s = self._strategy
        order = s.cache.order(order_id)
        if order is None or order.is_closed:
            return
        if order.is_pending_cancel:
            s.query_order(order)
            return
        if not s._checkpoint.note_cancel(ctx, [order_id]):
            return
        self._send_written_cancel(order)

    def _arm(self, ctx: PairContext, name: str, at_ns: int, action: Callable[[], None]) -> None:
        """Run ``action`` at ``at_ns``; a failure is logged, the per-bar backstop retries."""
        s = self._strategy
        if name in s.clock.timer_names():
            return

        def fire(_event: object) -> None:
            try:
                # A failure passes through the event, which judges what it left.
                with s._checkpoint.event():
                    action()
            except Exception as exc:  # noqa: BLE001 — a timer callback must not stop the engine; the per-bar check retries
                s.log.error(
                    f"[{ctx.pair}] Slot stop timer {name} failed: {type(exc).__name__}: {exc}",
                    color=LogColor.RED,
                )

        s.clock.set_time_alert_ns(name, at_ns, callback=fire)

    def _count_over_reduction(
        self, ctx: PairContext, name: str, quantity: Decimal, held: Decimal
    ) -> None:
        slots = ctx.protective_slots
        slots.over_reductions += 1
        self._strategy.log.warning(
            f"[{ctx.pair}] A stop closed more than slot {name} held ({quantity} against "
            f"{held}); the rest of the position gave up {quantity - held} "
            f"(over-reductions so far: {slots.over_reductions})",
            color=LogColor.YELLOW,
        )

    def _account_part_exit(self, ctx: PairContext, name: str, quantity: Decimal) -> None:
        """A stop of part ``name`` filled ``quantity``; anything past the part is counted."""
        slots = ctx.protective_slots
        part = slots.slot(name)
        held = part.quantity if part is not None else Decimal("0")
        if quantity > held:
            self._count_over_reduction(ctx, name, quantity, held)
        if part is not None:
            slots.record_part_exit(name, quantity)

    def _retire_orders_of_gone_parts(self, ctx: PairContext) -> None:
        """Retire and cancel what still rests for parts that no longer hold anything."""
        slots = ctx.protective_slots
        for order_id in slots.order_ids():
            owner = slots.owner_of(order_id)
            if owner is None or owner == POSITION_SLOT or slots.slot(owner) is not None:
                continue
            slots.end_replacement(owner)
            if not self._is_live(order_id):
                slots.detach_order(order_id)
                continue
            slots.retire_order(order_id)
            self._cancel(ctx, order_id)

    def _exit_at_market(self, ctx: PairContext, name: str, reason: str) -> None:
        """A stop the venue refused as triggering at once: its quantity leaves now."""
        slot = ctx.protective_slots.slot(name)
        if slot is None or slot.quantity <= 0:
            return
        missing = slot.quantity - self._covered(ctx, name)
        self._strategy.log.error(
            f"[{ctx.pair}] Slot {name} stop would trigger at once ({reason}); "
            f"{missing} leaves at the market",
            color=LogColor.RED,
        )
        if missing > 0:
            self._send(ctx, name, missing, slot.stop_price or Decimal("0"), at_market=True)

    def close_uncovered(self, ctx: PairContext, quantity: Decimal, why: str) -> bool:
        """Close ``quantity`` of the position at the market, as the position-wide stop would
        have. Whether a close was sent. Not where the stops of the position were found and
        could not be told apart: they may still rest."""
        slots = ctx.protective_slots
        if slots.unreclaimed:
            return False
        self._strategy.log.error(
            f"[{ctx.pair}] {why}: closing {quantity} at the market", color=LogColor.RED
        )
        price = slots.position.stop_price or Decimal("0")
        guard = self._quarantined(ctx)
        sent = self._send(ctx, POSITION_SLOT, quantity, price, at_market=True, guard=guard)
        return isinstance(sent, ClientOrderId)

    def _refresh_position(self, ctx: PairContext, position: Position) -> None:
        slots = ctx.protective_slots
        previous = slots.position.quantity
        quantity = Decimal(str(position.quantity))
        average = Decimal(str(position.avg_px_open)) if position.avg_px_open else Decimal("0")
        for name in slots.fit_to_position(quantity, average):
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

    def _reference_price(self, ctx: PairContext) -> Decimal | None:
        """The newest market price known here: the last fill or the last bar's close,
        whichever is later."""
        slots = ctx.protective_slots
        latest = self._strategy.cache.bar(ctx.bar_type)
        if latest is not None and int(latest.ts_event) >= slots.last_price_ns:
            return Decimal(str(latest.close))
        return slots.last_price

    def _is_long(self, ctx: PairContext) -> bool | None:
        positions = self._strategy.cache.positions_open(instrument_id=ctx.instrument_id)
        return positions[0].is_long if positions else None

    def _tick_size(self, ctx: PairContext) -> Decimal | None:
        instrument = self._strategy.cache.instrument(ctx.instrument_id)
        return Decimal(str(instrument.price_increment)) if instrument is not None else None

    def _bound(self, ctx: PairContext, slot: ProtectiveSlot) -> Decimal | None:
        """The loosest stop ``slot`` may carry now, from its own entries' average."""
        is_long = self._is_long(ctx)
        tick_size = self._tick_size(ctx)
        if is_long is None or tick_size is None:
            return None
        return slot_outer_bound(
            slot,
            Decimal(str(self._strategy.config.risk.trade.max_loss_pct)),
            tick_size,
            is_long=is_long,
        )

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
            bound=self._bound(ctx, slot),
        )

    def _initial_price(self, ctx: PairContext, slot: ProtectiveSlot) -> Decimal | None:
        """The price a slot is first protected at: the strategy's, else the bound."""
        s = self._strategy
        bound = self._bound(ctx, slot)
        if bound is None:
            return None
        requested = s.protective_stop_price(ctx, slot.name, slot.average_entry)
        if requested is None:
            requested = bound
        decision = self._decide(ctx, slot, None, Decimal(str(requested)), None)
        if decision.action is not StopAction.PLACE:
            s.log.error(
                f"[{ctx.pair}] Slot {slot.name} initial stop {requested} is unusable "
                f"({decision.reason}); protecting at the max_loss_pct bound",
                color=LogColor.RED,
            )
            decision = self._decide(ctx, slot, None, bound, None)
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

        def settled() -> None:
            if self._quarantined(ctx):
                self.quarantine.guard(ctx)
                return
            positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
            if not positions or ctx.protective_slots.unreclaimed:
                return
            self._refresh_position(ctx, positions[0])
            self._cover(ctx, POSITION_SLOT)

        self._arm(
            ctx,
            f"protective-cover-{ctx.instrument_id}",
            s.clock.timestamp_ns() + _SETTLE_NS,
            settled,
        )

    def _covered(self, ctx: PairContext, name: str) -> Decimal:
        """Open quantity of the slot's orders, as the venue last reported it; an order
        being cancelled covers nothing."""
        s = self._strategy
        slots = ctx.protective_slots
        covered = Decimal("0")
        for order_id in slots.order_ids(name):
            if order_id in slots.superseded:
                continue
            order = s.cache.order(order_id)
            if order is not None and not order.is_closed:
                covered += Decimal(str(order.leaves_qty))
        return covered

    def position_stop_ids(self, ctx: PairContext) -> list[ClientOrderId]:
        """The orders that cover the whole position; a part's stop comes on top of them."""
        slots = ctx.protective_slots
        return [oid for oid in slots.order_ids(POSITION_SLOT) if oid not in slots.superseded]

    def uncovered(self, ctx: PairContext, position: Position) -> Decimal:
        """How much of the position no position-wide stop covers, sent ones counted."""
        if self._quarantined(ctx):
            return self.quarantine.uncovered(ctx)
        held = Decimal(str(position.quantity))
        return max(held - self._covered(ctx, POSITION_SLOT), Decimal("0"))

    def _cover(self, ctx: PairContext, name: str) -> None:
        """Give slot ``name`` a price if it has none, then cover what is missing.

        A slot being replaced is left alone: the replacing stop carries its whole
        quantity, and anything the slot grew by meanwhile is covered once it is done
        (or given up). A slot whose own entries now average so that its resting stop is
        looser than the bound has what is missing covered at the bound; where the venue
        allows, the whole slot is replaced at the bound instead.
        """
        s = self._strategy
        slots = ctx.protective_slots
        slot = slots.slot(name)
        if slot is None or slot.quantity <= 0 or slots.replacement(name) is not None:
            return
        if slot.stop_price is None:
            slot.stop_price = self._initial_price(ctx, slot)
            if slot.stop_price is None:
                return
        price = slot.stop_price
        bound = self._bound(ctx, slot)
        is_long = self._is_long(ctx)
        if bound is not None and is_long is not None and is_tighter(bound, price, is_long=is_long):
            resting = self._live_orders(ctx, name)
            capabilities, venue = self._capabilities(ctx)
            if not resting:
                slot.stop_price = bound
            elif capabilities is not None and capabilities.place_then_cancel:
                s.log.warning(
                    f"[{ctx.pair}] Slot {name}'s stop {price} is looser than its bound {bound} "
                    "after an add; replacing it at the bound",
                    color=LogColor.YELLOW,
                )
                if self._start_replacement(ctx, slot, bound, resting) is not _Held.BACK:
                    return
                s.log.warning(
                    f"[{ctx.pair}] Slot {name}'s replacement could not be written to the "
                    "checkpoint; the added quantity is covered at the bound instead",
                    color=LogColor.YELLOW,
                )
            else:
                s.log.warning(
                    f"[{ctx.pair}] Slot {name}'s resting stops at {price} are looser than its "
                    f"bound {bound} after an add and this venue cannot replace them ({venue}); "
                    "the added quantity is covered at the bound",
                    color=LogColor.YELLOW,
                )
            price = bound
        missing = slot.quantity - self._covered(ctx, name)
        if missing > 0:
            self._send(ctx, name, missing, price)

    def _send(
        self,
        ctx: PairContext,
        name: str,
        quantity: Decimal,
        price: Decimal,
        *,
        at_market: bool = False,
        replacing: tuple[ClientOrderId, ...] | None = None,
        guard: bool = False,
    ) -> ClientOrderId | _Held | None:
        """Place one stop for ``quantity`` of slot ``name`` at ``price``.

        A stop already through the market cannot rest; the slot's quantity leaves at
        the market instead, which is where the stop would have filled. ``replacing``
        names the old stops this one replaces; the replacement is on record before the
        order goes out, so an answer that arrives at once already finds it. Returns
        the order sent, or None when nothing went out.

        The order is written to the checkpoint before it is sent. If that cannot be
        written, a replacing stop is held back (``_Held.BACK``): the slot's resting
        stops still protect it. Any other stop or exit is sent all the same, since
        without it quantity would rest unprotected.

        For a quarantined instrument only a ``guard`` goes out, and no slot owns it.

        Nothing goes out while the runner flattens before a stop, whoever asks (a timer,
        a fill, a refusal): it closes the position once no order rests.
        """
        s = self._strategy
        slots = ctx.protective_slots
        if s._checkpoint.flattening:
            s.log.warning(
                f"[{ctx.pair}] Slot {name}: no order is placed for {quantity}, the runner is "
                "closing the position before a stop",
                color=LogColor.YELLOW,
            )
            return None
        if self._quarantined(ctx) and not guard:
            s.log.error(
                f"[{ctx.pair}] Slot {name}: no stop is placed for {quantity}, the instrument "
                "is quarantined",
                color=LogColor.RED,
            )
            return None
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
        last = self._reference_price(ctx)
        through = at_market or (last is not None and (price >= last if is_long else price <= last))
        client_order_id = self._next_order_id(ctx, name)
        if through:
            order = s.order_factory.market(
                instrument_id=ctx.instrument_id,
                order_side=side,
                quantity=order_quantity,
                reduce_only=read_order_form(s.cache, ctx.instrument_id, s.log.warning).reduce_only,
                tags=tags,
                client_order_id=client_order_id,
            )
        else:
            order = cast(StopLossSubmitter, ctx.sl_submitter).create_order_from_price(
                instrument_id=ctx.instrument_id,
                side=side,
                quantity=order_quantity,
                stop_price=price,
                tags=tags,
                client_order_id=client_order_id,
            )
            if order is None:
                return None
        order_id = cast(ClientOrderId, order.client_order_id)
        now_ns = s.clock.timestamp_ns()
        replacement = (
            Replacement(incoming=order_id, price=price, retiring=replacing, started_ns=now_ns)
            if replacing is not None
            else None
        )
        order_type, sent_quantity = (
            "MARKET" if through else "STOP_MARKET",
            order_quantity.as_decimal(),
        )
        if not s._checkpoint.note_send(
            ctx,
            order_id,
            slot=name,
            side=side.name,
            order_type=order_type,
            trigger_price=None if through else price,
            quantity=sent_quantity,
            replacement=replacement,
            guard=guard,
        ):
            if replacement is not None:
                s.log.error(
                    f"[{ctx.pair}] Slot {name}'s replacing stop at {price} could not be "
                    "written to the checkpoint; it is not sent and the resting stops stay",
                    color=LogColor.RED,
                )
                # It never goes out, so no later write may say it might have.
                s._checkpoint.withdraw_send(ctx, order_id)
                return _Held.BACK
            s.log.error(
                f"[{ctx.pair}] Slot {name} order {order_id} could not be written to the "
                "checkpoint; it is sent all the same, since nothing else covers it",
                color=LogColor.RED,
            )
        if guard:
            slots.attach_guard(order_id, GuardSent(side.name, order_type, sent_quantity))
        else:
            slots.attach_order(name, order_id, sent_quantity)
        if replacement is not None:
            slots.begin_replacement(name, replacement)
        s._shutdown_repair.before_submit(ctx.instrument_id)
        refused = cast(bool | None, s.submit_order(order)) is False
        s._shutdown_repair.after_submit(ctx.instrument_id, refused=refused)
        if guard or (name == POSITION_SLOT and replacing is None):
            s._unprotected.dispatched(ctx, sent=not refused)
        if refused:
            slots.detach_order(order_id)
            if guard:
                slots.repair_deadlines[GUARD] = s._shutdown_repair.cooldown_until(
                    ctx.instrument_id, now_ns + REPAIR_COOLDOWN_NS
                )
            if replacing is not None:
                slots.end_replacement(name)
            s.log.error(
                f"[{ctx.pair}] Slot {name} stop was refused locally before dispatch; "
                "coverage is restored after a cooldown",
                color=LogColor.RED,
            )
            return None
        if replacing is not None:
            self._arm(
                ctx,
                f"protective-replace-{order_id}",
                now_ns + _REPLACE_TIMEOUT_NS,
                lambda: self._time_out(ctx, name, order_id),
            )
        if through:
            s.log.warning(
                f"[{ctx.pair}] Slot {name} stop {price} is already through the market "
                f"({last}); {order_quantity} leaves at the market",
                color=LogColor.YELLOW,
            )
        else:
            s.log.info(
                f"[{ctx.pair}] {'Guard' if guard else f'Slot {name}'} stop {order_id}: "
                f"{order_quantity} at {price}",
                color=LogColor.RED,
            )
        return order_id

    def _next_order_id(self, ctx: PairContext, name: str) -> ClientOrderId:
        """The id of the next order of slot ``name``: whose it is, which position, when."""
        s = self._strategy
        cycle, sequence = ctx.protective_slots.take_sequence(
            s.clock.timestamp_ns() // 1_000_000, floor=self._cycle_floor
        )
        self._cycle_floor = max(self._cycle_floor, cycle)
        return ClientOrderId(
            SlotOrderId(owner_token(str(s.strategy_id)), cycle, sequence, name).encode()
        )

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
