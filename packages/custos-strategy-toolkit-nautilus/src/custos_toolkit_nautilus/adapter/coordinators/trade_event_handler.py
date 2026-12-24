"""Trade-event tracking component.

Holds the order/position event bodies: entry-order tracker cleanup, post-fill
protection dispatch, and position-close cleanup. Injects a strategy reference and
reaches ``cache`` / ``log`` / ``config``
/ ``_mode`` plus ``_order_signal_map``
/ ``_risk_controller`` / ``_capital_allocator`` / ``_get_risk_equity`` /
``_sltp_coordinator`` / ``_get_context_from_instrument`` /
``on_trade_closed`` through it.

The nautilus event callbacks (``on_order_filled`` etc.) stay on the Strategy
class -- the engine dispatches them by name and subclasses chain ``super()`` --
their thin shells delegate the body to this component's ``handle_*`` methods.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, cast

from custos_toolkit.risk import RiskController
from custos_toolkit_nautilus.adapter.coordinators.entry_reservation import release_unfilled_entry
from nautilus_trader.common import LogColor
from nautilus_trader.model import (
    OrderCanceled,
    OrderFilled,
    PositionClosed,
)

from custos_toolkit_nautilus.adapter.runtime_types import Indicator

if TYPE_CHECKING:
    from custos_toolkit_nautilus.adapter.pair_context import PairContext
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy


def observe_lifecycle(strategy: NautilusTradingStrategy, ctx: PairContext) -> None:
    """Tell ``ctx``'s tracker what position the cache holds now, so a new lifecycle (a
    position opened, flipped, or closed and opened again) begins when it is first seen.

    Called on every fill (NautilusTrader updates the position before it publishes the
    fill), at a restart's recovery, and before a refusal of the reduce-only form is
    recorded. Seen late, a lifecycle begins late, which only keeps an earlier refusal from
    counting for it. More than one open position for the instrument is no single
    lifecycle."""
    positions = [
        position
        for position in strategy.cache.positions_open(instrument_id=ctx.instrument_id)
        if not position.is_closed
    ]
    ts_opened = int(positions[0].ts_opened) if len(positions) == 1 else None
    ctx.order_tracker.observe_position(ts_opened, strategy.clock.timestamp_ns())


def protection_atr(ctx: PairContext) -> Decimal | None:
    """The ATR protection may be sized with.

    An entry still in flight already carries the ATR its protection was planned against;
    prefer it. Otherwise the live reading is the best available input: a repair has no entry
    of its own, and an entry adopted at a start may have been taken up before the indicator
    was ready. None means the data genuinely is not there, which the caller reports rather
    than passing off as a completed repair.
    """
    pending_atr = ctx.position_tracker.pending_entry_atr
    if pending_atr is not None:
        return pending_atr
    indicator = cast(Indicator | None, ctx.indicators.get("atr"))
    if indicator and indicator.initialized:
        return Decimal(str(indicator.value))
    return None


class TradeEventHandler:
    """Order / position event tracking.

    Dependencies are reached through ``self._strategy``.
    """

    def __init__(self, strategy: NautilusTradingStrategy) -> None:
        self._strategy = strategy

    def handle_order_filled(self, event: OrderFilled) -> None:
        """Track filled orders - route to correct pair context."""
        s = self._strategy
        ctx = s._get_context_from_instrument(event.instrument_id)
        if ctx is None:
            return

        # Slot stops are accounted before the entry-ownership gate below: their fills
        # are not entries, and the position-wide slot follows every fill.
        if s._mode.uses_strategy_stops:
            s._protective_stops.on_fill(ctx, event)

        # A scaled take-profit level is spent by its fill, not by the price that
        # triggered it. This is settled before the entry-ownership gate below, which
        # returns early for any fill that is not the tracked entry.
        if ctx.tick_monitor is not None:
            ctx.tick_monitor.confirm_level_order(
                event.client_order_id, Decimal(str(event.last_qty))
            )

        # Binance's user stream is account-wide. When two nodes share an account,
        # a sibling order fill can arrive while this strategy still has its own entry
        # signal pending. Only the exact tracked entry may consume that signal and arm
        # its protection; otherwise the sibling fill steals the pending signal and this
        # instance later ignores its own fill.
        tracked_entry_id = ctx.order_tracker.entry_order_id
        pending_signal = ctx.position_tracker.pending_signal
        is_tracked_entry_fill = (
            tracked_entry_id is not None and tracked_entry_id == event.client_order_id
        )
        if event.client_order_id in ctx.unowned_entry_order_ids:
            # An entry from before the start that nothing here follows: no signal of this
            # run belongs to it, but the position it opens is this strategy's to protect.
            s._reconciler.protect_unowned_fill(ctx, Decimal(str(event.last_qty)))
            return
        if pending_signal is not None and not is_tracked_entry_fill:
            return

        order = s.cache.order(event.client_order_id)
        order_is_terminal = bool(order is not None and order.is_closed)

        s.log.info(
            f"[{ctx.pair}] Order FILLED: {event.order_side} {event.last_qty} @ {event.last_px}",
            color=LogColor.CYAN,
        )

        # The order is done, so its signal link can go. This used to ride along inside
        # a telemetry block; the telemetry is gone and the cleanup is not optional --
        # the map is per-order and nothing else drops entries on a fill.
        if order_is_terminal:
            s._order_signal_map.pop(str(event.client_order_id), None)

        protection_quantity = Decimal("0")
        initialize_position = False
        if is_tracked_entry_fill:
            protection_quantity, initialize_position = ctx.order_tracker.record_entry_fill(
                Decimal(str(event.last_qty))
            )

        pos_config = s.config.position
        if pos_config.capital_mode == "compound":
            equity = s._get_risk_equity()
            cast(RiskController, s._risk_controller).update_peak_equity(equity)

        if pending_signal is not None and protection_quantity > 0:
            signal = pending_signal
            entry_atr = protection_atr(ctx)
            if entry_atr is not None and ctx.position_tracker.pending_entry_atr is None:
                ctx.position_tracker.set_pending_signal(signal, entry_atr)

            positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
            position = positions[0] if positions else None

            # The entry was recorded from the signal bar's close; the venue now
            # says what it cost. Protection is priced off this, so correct it
            # before any protective order is built. avg_px_open is already the
            # weighted average, so partial and multiple fills need no arithmetic
            # here -- and the tick path, which seeds from the fill price, ends up
            # on the same basis as the exchange path.
            if position is not None and position.avg_px_open is not None:
                try:
                    corrected = Decimal(str(position.avg_px_open))
                except (InvalidOperation, ValueError):
                    # An unreadable average must not take the protection down with
                    # it: the fill is real and the position needs a stop. Keep the
                    # reference price and say so, rather than aborting the handler.
                    s.log.error(
                        f"[{ctx.pair}] Could not read the position's average open price "
                        f"({position.avg_px_open!r}); protection stays priced off the "
                        "signal bar",
                        color=LogColor.RED,
                    )
                else:
                    ctx.position_tracker.correct_entry_price(corrected)

            # Only tag reversal entries: SL/TP submitted here for a normal entry
            # belong to the current position and must be cancelled on close by
            # on_position_closed. Per-mode post-fill protection is dispatched by
            # SLTPMode.on_entry_filled.
            if initialize_position:
                ctx.sl_tp_submitted_for_reversal = ctx.pending_entry_is_reversal
                ctx.pending_entry_is_reversal = False
            s._mode.on_entry_filled(
                s,
                ctx,
                signal,
                position,
                event.last_px,
                entry_atr,
                protection_quantity=protection_quantity,
                initialize_position=initialize_position,
            )

        # An OrderFilled event is one trade lot. Keep the entry and pending signal
        # correlated across partial fills; release them only when the cached source
        # order confirms a terminal state. A later OrderCanceled event owns the
        # partial-fill-then-cancel terminal path.
        if is_tracked_entry_fill and order_is_terminal:
            ctx.order_tracker.clear_entry_order()
            ctx.position_tracker.clear_pending_signal()
            ctx.pending_entry_is_reversal = False

    def handle_position_closed(self, event: PositionClosed) -> None:
        """Track closed positions - route to correct pair context."""
        s = self._strategy
        ctx = s._get_context_from_instrument(event.instrument_id)
        if ctx is None:
            return

        realized_pnl = (
            event.realized_pnl.as_decimal() if event.realized_pnl is not None else Decimal("0")
        )
        pnl_color = LogColor.GREEN if realized_pnl > 0 else LogColor.RED
        s.log.info(f"[{ctx.pair}] Position CLOSED: realized_pnl={realized_pnl}", color=pnl_color)

        # Book the result against the day the position actually closed on. The
        # event carries that time; the next entry check may be on the other side
        # of midnight, and advancing the boundary there instead would clear this
        # loss along with yesterday's.
        closed_at = int(event.ts_event)
        cast(RiskController, s._risk_controller).record_trade(realized_pnl, closed_at)

        if s._capital_allocator:
            s._capital_allocator.release(ctx.pair, ctx.allocated_capital)
            ctx.allocated_capital = Decimal("0")

        # Cancel all SL/TP orders on position close to prevent orphaned orders.
        # Skip cancellation if SL/TP were just submitted for an incoming reversal position.
        pending_entry_signal = ctx.position_tracker.pending_signal
        pending_entry_atr = ctx.position_tracker.pending_entry_atr
        # Bind the signal itself rather than a bare flag: the invariant "a reversal
        # entry continues only when a pending signal exists" is then stated once and
        # carries through to the re-arm below.
        # What outlives this close? Two things can. The entry order may still be at
        # the venue with more to fill, or on its way there with no answer yet -- reversal
        # is only one way that happens, a half-filled entry whose half got stopped out is
        # another, an add sent just before the stop fired a third, and all need the
        # ownership kept or the later fill arrives unowned and unprotected. And on a
        # netting reversal the replacement position is already in the cache, its
        # protection seeded by the fill that opened it.
        entry_order_id = ctx.order_tracker.entry_order_id
        entry_order = s.cache.order(entry_order_id) if entry_order_id is not None else None
        entry_may_still_fill = entry_order is not None and not entry_order.is_closed
        reversal_entry_signal = (
            pending_entry_signal
            if entry_order_id is not None
            and (
                ctx.sl_tp_submitted_for_reversal
                or getattr(ctx, "pending_entry_is_reversal", False)
                or entry_may_still_fill
            )
            else None
        )
        reversal_entry_continues = reversal_entry_signal is not None
        surviving_positions = s.cache.positions_open(instrument_id=ctx.instrument_id)

        if ctx.sl_tp_submitted_for_reversal:
            s.log.info(
                f"[{ctx.pair}] Skipping SL/TP cancellation — reversal SL/TP already submitted",
                color=LogColor.YELLOW,
            )
            ctx.sl_tp_submitted_for_reversal = False
            # This branch skips cancel_sl_tp_orders (which normally clears the tracker),
            # so clear just the close gate here -- a stale in-flight deadline must not
            # block the new reversed position from closing. The reversal SL/TP stay intact.
            ctx.order_tracker.clear_closing()
        elif reversal_entry_continues:
            # A partial fill can close the old side exactly before later lots open
            # target-direction exposure. Cancel the old position's protection, but
            # preserve the source entry correlation and pending signal for those lots.
            cancelled = s._sltp_coordinator.cancel_sl_tp_orders(ctx, preserve_entry=True)
            if s._mode.uses_strategy_stops:
                cancelled += s._protective_stops.on_position_closed(ctx)
            ctx.pending_entry_is_reversal = False
            if cancelled > 0:
                s.log.info(
                    f"[{ctx.pair}] Cancelled {cancelled} old-position SL/TP orders "
                    "while reversal entry remains in flight",
                    color=LogColor.YELLOW,
                )
        else:
            ctx.pending_entry_is_reversal = False
            cancelled = s._sltp_coordinator.cancel_sl_tp_orders(ctx)
            if s._mode.uses_strategy_stops:
                cancelled += s._protective_stops.on_position_closed(ctx)
            if cancelled > 0:
                s.log.info(
                    f"[{ctx.pair}] Cancelled {cancelled} SL/TP orders on position close",
                    color=LogColor.YELLOW,
                )

        # Only reset the position view when nothing is left holding it, and nothing
        # is about to. A netting reversal has already opened the replacement. An
        # entry still working at the venue has not opened its position yet, but the
        # entry price recorded here is what its protection will be sized against --
        # resetting it to zero makes the later fill unpriceable.
        if not surviving_positions and not entry_may_still_fill:
            ctx.position_tracker.reset()
        elif not surviving_positions:
            # The entry outlives the position it opened. Its running total does not:
            # the protection that total accounts for went with the position, so the
            # next lot has to read as the first exposure of a new one rather than as
            # a continuation of a position that is no longer there.
            ctx.order_tracker.rebase_entry_protection()
        if reversal_entry_signal is not None:
            ctx.position_tracker.set_pending_signal(reversal_entry_signal, pending_entry_atr)
        # Position confirmed flat -> reset the consecutive close-reject halt count. Both the
        # normal and reversal close paths converge here, so this is the single point that
        # owns the reset (clear()/clear_closing() must not, they also run on the reject path).
        ctx.order_tracker.reset_close_rejects()
        ctx.break_even_applied = False
        # Note: order_tracker.clear() is called inside cancel_sl_tp_orders
        # The monitor describes the position being held, not the one that just
        # ended. On a reversal the fill that opened the replacement has already
        # seeded it, and there is no generic PositionOpened callback that would
        # build it again if it were cleared here.
        if ctx.tick_monitor and not surviving_positions:
            ctx.tick_monitor.reset()

        # Business hook: trade-result feedback (realized PnL) for martingale / adaptive
        # strategies to retune, without overriding the heavy on_position_closed callback.
        # Run after close cleanup, and a failure of it is the strategy's own: it is
        # logged here, so the close the cleanup settled is not taken for an event that
        # failed half way. What the hook itself changed is judged all the same: an
        # instrument whose slot state it changed before failing is quarantined.
        try:
            with s._checkpoint.judged("on_trade_closed"):
                s.on_trade_closed(ctx, realized_pnl)
        except Exception as exc:  # noqa: BLE001 — the hook is strategy code; the close is settled
            s.log.error(
                f"[{ctx.pair}] on_trade_closed failed: {type(exc).__name__}: {exc}",
                color=LogColor.RED,
            )

    def handle_order_canceled(self, event: OrderCanceled) -> None:
        """Handle order canceled event - clean up entry order tracker."""
        s = self._strategy
        ctx = s._get_context_from_instrument(event.instrument_id)
        if ctx is None:
            return

        # A canceled order will never fill, so its signal link goes here.
        s._order_signal_map.pop(str(event.client_order_id), None)
        if s._mode.uses_strategy_stops:
            s._protective_stops.on_canceled(ctx, event.client_order_id)

        # Likewise it took no quantity, so any scaled level it carried is still owed.
        if ctx.tick_monitor is not None:
            ctx.tick_monitor.release_level_order(event.client_order_id)

        # Clean up entry order tracker if this was our tracked entry order
        if (
            ctx.order_tracker.entry_order_id is not None
            and ctx.order_tracker.entry_order_id == event.client_order_id
        ):
            release_unfilled_entry(s, ctx)
            ctx.order_tracker.clear_entry_order()
            # Entry cancel confirmation is terminal: a leftover pending_signal /
            # pending_entry_is_reversal would be consumed by any later fill on the
            # same instrument and submit stale SL/TP. Note: the cancel_rejected path
            # does NOT clear (cancel failure means the order may still fill).
            ctx.position_tracker.clear_pending_signal()
            ctx.pending_entry_is_reversal = False
            s.log.info(
                f"[{ctx.pair}] Entry order canceled: {event.client_order_id}",
                color=LogColor.YELLOW,
            )
