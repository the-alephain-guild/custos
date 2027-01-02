"""SL/TP order coordination component.

Holds the stop-loss / take-profit submission, cancellation, and break-even
relocation bodies. Injects a strategy reference and reaches ``cache`` / ``log`` /
``config`` / ``_mode`` / ``submit_order`` / ``cancel_order`` / ``_order_calculator``
/ ``_order_signal_map`` through it.

Callers reach these via ``strategy._sltp_coordinator``:
SLTPMode.on_entry_filled (post-fill protection), OrderReconciler (restart
re-protection), TradeEventHandler (cancel on close), and the bar pipeline
(``SignalExecutionCoordinator.manage_positions_for_pair`` break-even).
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, cast

from custos_toolkit.signals.types import Signal, SignalDirection
from nautilus_trader.common import LogColor
from nautilus_trader.model import OrderSide, Quantity

from custos_toolkit_nautilus.adapter.coordinators.entry_reservation import clear_settled_orders
from custos_toolkit_nautilus.adapter.coordinators.trade_event_handler import protection_atr
from custos_toolkit_nautilus.adapter.orders import (
    StopLossSubmitter,
    TakeProfitSubmitter,
    align_stop_price_to_tick,
)
from custos_toolkit_nautilus.adapter.pair_context import LastStop
from custos_toolkit_nautilus.adapter.runtime_types import Order, Position
from custos_toolkit_nautilus.adapter.signal_correlation import make_signal_tag
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode

if TYPE_CHECKING:
    from custos_toolkit_nautilus.adapter.pair_context import PairContext
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy


class SLTPCoordinator:
    """SL/TP submission, cancellation, and break-even relocation.

    Dependencies are reached through ``self._strategy``.
    """

    def __init__(self, strategy: NautilusTradingStrategy) -> None:
        self._strategy = strategy

    def _link_order_to_signal(self, order: Order, ctx: PairContext) -> None:
        """Link an SL/TP order to the open position's entry signal.

        Registered in ``_order_signal_map``, which complements the tag the order also
        carries: the tag survives a restart and the map survives a fill (a market
        order's tags are gone from the cache once it fills).
        """
        s = self._strategy
        if order is not None and ctx.active_signal_id:
            s._order_signal_map[str(order.client_order_id)] = ctx.active_signal_id

    def _signal_tags(self, ctx: PairContext) -> list[str] | None:
        """Order tag for the open position's entry signal.

        Tags SL/TP orders with ``signal_id:<id>`` so a protective order says which
        entry it is protecting -- nothing else in the execution stream does. Returns
        None when there is no entry signal.
        """
        if ctx.active_signal_id:
            return [make_signal_tag(ctx.active_signal_id)]
        return None

    def move_stop_to_break_even(
        self, ctx: PairContext, position: Position, entry_price: Decimal
    ) -> None:
        """Move stop loss to break-even (entry price) for a specific pair."""
        s = self._strategy
        instrument = s.cache.instrument(ctx.instrument_id)
        if instrument is None:
            return

        # A cash account has no coins for the new stop until the old one is gone.
        if s._spot_release.move_stop(ctx, entry_price, Decimal(str(position.quantity))):
            return

        # Cancel existing SL order(s) depending on mode
        if s._mode is SLTPMode.EXCHANGE:
            for sl_order_id in ctx.order_tracker.sl_order_ids:
                order = s.cache.order(sl_order_id)
                if order and order.is_open:
                    s.cancel_order(order)
                ctx.order_tracker.remove_order(sl_order_id)
        elif s._mode is SLTPMode.HYBRID:
            for exchange_sl_id in ctx.order_tracker.exchange_sl_order_ids:
                order = s.cache.order(exchange_sl_id)
                if order and order.is_open:
                    s.cancel_order(order)
                ctx.order_tracker.remove_order(exchange_sl_id)

        # Build the break-even SL at the entry price via the StopLossSubmitter
        # shared primitive: unified side-aware tick alignment + reduce-only. The
        # entry comes from the fill avg price (already on the tick grid), so
        # alignment does not change the trigger; the primitive's side-aware
        # rounding only differs from nearest if entry is ever sub-tick.
        side = OrderSide.SELL if position.is_long else OrderSide.BUY
        new_sl = cast(StopLossSubmitter, ctx.sl_submitter).create_order_from_price(
            instrument_id=ctx.instrument_id,
            side=side,
            quantity=position.quantity,
            stop_price=entry_price,
            tags=self._signal_tags(ctx),  # SL order carries signal_id tag
        )
        if new_sl is None:
            return

        # Every mode that reaches this point has just put a real reduce-only stop on
        # the exchange, so every mode must own it. Tick mode used to fall through
        # here: the full tick exit then saw a resting reduce-only order, asked for it
        # to be cancelled, and the cancel walked a tracker that had never heard of it
        # -- an exit waiting on a request that was never sent.
        if s._mode is SLTPMode.HYBRID:
            ctx.order_tracker.set_exchange_sl_order(new_sl.client_order_id, position.quantity)
        else:
            ctx.order_tracker.set_sl_order(new_sl.client_order_id, position.quantity)

        if not self._dispatch_protection(ctx, new_sl, "Break-even stop"):
            return
        self._link_order_to_signal(new_sl, ctx)
        ctx.break_even_applied = True
        s.log.info(
            f"[{ctx.pair}] Break-even: SL moved to entry price {new_sl.trigger_price}",
            color=LogColor.GREEN,
        )

    def put_back_stop(
        self, ctx: PairContext, price: Decimal, quantity: Decimal, *, exchange_managed: bool
    ) -> bool:
        """Place a stop that was taken down to sell the coins it held, at the price it had."""
        order = cast(StopLossSubmitter, ctx.sl_submitter).create_order_from_price(
            instrument_id=ctx.instrument_id,
            side=OrderSide.SELL,
            quantity=quantity,
            stop_price=price,
            tags=self._signal_tags(ctx),
        )
        if order is None:
            return False
        track = ctx.order_tracker
        (track.add_exchange_sl_order if exchange_managed else track.add_sl_order)(
            order.client_order_id, quantity
        )
        if not self._dispatch_protection(ctx, order, "Stop put back"):
            return False
        self._link_order_to_signal(order, ctx)
        self._strategy.log.info(
            f"[{ctx.pair}] STOP_LOSS: put back at {order.trigger_price} for {quantity}",
            color=LogColor.GREEN,
        )
        return True

    def dispatch_take_profit(self, ctx: PairContext, order: Order) -> bool:
        """Submit a tracked profit-taking order and unwind a definite local refusal."""
        if self._dispatch_protection(ctx, order, "Take-profit", stop=False):
            return True
        if ctx.tick_monitor is not None:
            ctx.tick_monitor.release_level_order(order.client_order_id)
        return False

    def _dispatch_protection(
        self, ctx: PairContext, order: Order, kind: str, *, stop: bool = True
    ) -> bool:
        """Send a protective order, and un-register it if it never left. A take-profit
        (``stop`` false) is no protection: a shutdown does not count it among its repairs.

        The local gate refuses before the order reaches the native cache, so there
        is no OrderRejected callback and the repairer -- which only drops orders
        the cache reports as terminal -- would treat the entry as protection in
        flight forever. Registration happens before dispatch so a report that
        races back finds its owner; a refusal has to undo it.

        A submission that raises is told apart by what the engine holds. NautilusTrader
        caches an order before it sends it, so one the cache does not have never left:
        that is a refusal, and is undone like one. One the cache has may have left: its
        registration stays, its cover is read from the cache, and it is not sent again.
        Where the cache cannot be read just then, the order may have left: its registration
        stays and it is not sent again at once, but it is marked, and judged again by the
        cache once that can be read (``OrderReconciler.covered_quantity``).
        """
        s = self._strategy
        effect = (
            "coverage released, position is unprotected until the next repair window"
            if stop
            else "it is tried again later, and the stop is not affected"
        )
        if stop:
            self.remember_stop(ctx, order)
            s._shutdown_repair.before_submit(ctx.instrument_id)
        try:
            dispatched = cast(bool | None, s.submit_order(order))
        except Exception as exc:
            try:
                held = s.cache.order(order.client_order_id) is not None
            except Exception:  # noqa: BLE001 — what cannot be read may have left
                held = True
                ctx.order_tracker.mark_submission_unknown(order.client_order_id)
            if stop:
                s._shutdown_repair.after_submit(ctx.instrument_id, refused=not held)
                s._unprotected.dispatched(ctx, sent=held)
            if held:
                raise
            ctx.order_tracker.remove_order(order.client_order_id)
            s.log.error(
                f"[{ctx.pair}] {kind} failed before the engine held it "
                f"(id={order.client_order_id}, error_type={type(exc).__name__}); {effect}",
                color=LogColor.RED,
            )
            return False
        if stop:
            s._shutdown_repair.after_submit(ctx.instrument_id, refused=dispatched is False)
            s._unprotected.dispatched(ctx, sent=dispatched is not False)
        if dispatched is not False:
            return True
        ctx.order_tracker.remove_order(order.client_order_id)
        s.log.error(
            f"[{ctx.pair}] {kind} was refused locally before dispatch "
            f"(id={order.client_order_id}); {effect}",
            color=LogColor.RED,
        )
        return False

    def cancel_sl_tp_orders(self, ctx: PairContext, *, preserve_entry: bool = False) -> int:
        """Cancel all tracked SL/TP orders for a specific pair.

        ``preserve_entry`` is used only when a partially filled reversal has closed
        the old position but its source entry order can still open the new side.
        """
        s = self._strategy
        cancelled = 0

        # Cancel tick-based SL order
        for sl_order_id in ctx.order_tracker.sl_order_ids:
            order = s.cache.order(sl_order_id)
            if order and order.is_open:
                s.cancel_order(order)
                s.log.info(f"[{ctx.pair}] Cancelled SL order: {sl_order_id}")
                cancelled += 1

        # Cancel exchange safety SL order (hybrid mode)
        for exchange_sl_id in ctx.order_tracker.exchange_sl_order_ids:
            order = s.cache.order(exchange_sl_id)
            if order and order.is_open:
                s.cancel_order(order)
                s.log.info(f"[{ctx.pair}] Cancelled exchange SL order: {exchange_sl_id}")
                cancelled += 1

        # Cancel all TP orders
        for tp_id in ctx.order_tracker.tp_order_ids:
            order = s.cache.order(tp_id)
            if order and order.is_open:
                s.cancel_order(order)
                s.log.info(f"[{ctx.pair}] Cancelled TP order: {tp_id}")
                cancelled += 1

        if preserve_entry:
            ctx.order_tracker.clear_protection_orders()
        else:
            clear_settled_orders(s, ctx)
        return cancelled

    def cancel_exchange_safety_sl(self, ctx: PairContext) -> bool:
        """Cancel exchange safety net stop loss for a specific pair.

        Note: this has no current production caller (only a guard test references it)
        -- a candidate for a separate dead-code review; preserved as-is here.
        """
        s = self._strategy
        exchange_sl_order_ids = ctx.order_tracker.exchange_sl_order_ids
        if not exchange_sl_order_ids:
            return False

        cancelled = False
        for exchange_sl_order_id in exchange_sl_order_ids:
            order = s.cache.order(exchange_sl_order_id)
            if order and order.is_open:
                s.cancel_order(order)
                s.log.info(f"[{ctx.pair}] Cancelled safety SL: {exchange_sl_order_id}")
                cancelled = True
            ctx.order_tracker.remove_order(exchange_sl_order_id)
        return cancelled

    def submit_stop_loss(
        self,
        ctx: PairContext,
        signal: Signal,
        *,
        quantity: Quantity | Decimal | None = None,
        atr: Decimal | None = None,
        price: Decimal | None = None,
    ) -> Order | None:
        """Submit stop loss order for a specific pair.

        ``atr`` lets a caller that is not the entry path -- protection repair, which
        owns no entry of its own -- supply the sizing input directly. Passing it
        through the pending-entry state instead would overwrite an in-flight entry's
        context. Omitted, the pending entry's ATR is used, which is the entry path's
        own behaviour. ``price`` is for one that knows where the stop goes already.

        An ATR stop without an ATR is placed at the ``max_loss_pct`` bound: a position is
        not left without a stop because an indicator is not ready. Returns the submitted
        order, or None when there was none to submit.
        """
        s = self._strategy
        entry_price = ctx.position_tracker.first_entry_price
        if entry_price <= 0:
            return None

        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        position = positions[0] if positions else None
        if position is None:
            return None

        sizing_atr = atr if atr is not None else ctx.position_tracker.pending_entry_atr
        if price is None and sizing_atr is None:
            price = self._price_without_atr(ctx, position)
        submitter = cast(StopLossSubmitter, ctx.sl_submitter)
        if price is None:
            order = submitter.create_order(
                instrument_id=ctx.instrument_id,
                signal=signal,
                entry_price=entry_price,
                atr=sizing_atr,
                position=position,
                tags=self._signal_tags(ctx),  # SL order carries signal_id tag
                quantity=quantity,
            )
        else:
            order = submitter.create_order_from_price(
                instrument_id=ctx.instrument_id,
                side=OrderSide.SELL if position.is_long else OrderSide.BUY,
                quantity=position.quantity if quantity is None else quantity,
                stop_price=price,
                tags=self._signal_tags(ctx),
            )
        if order is None:
            return None

        protected_quantity = position.quantity if quantity is None else quantity
        ctx.order_tracker.add_sl_order(order.client_order_id, protected_quantity)
        if not self._dispatch_protection(ctx, order, "Stop-loss"):
            return None
        self._link_order_to_signal(order, ctx)
        s.log.info(
            f"[{ctx.pair}] STOP_LOSS: submitted (id={order.client_order_id})",
            color=LogColor.RED,
        )
        return order

    def loss_bound(self, position: Position) -> Decimal:
        """Where the position has lost ``max_loss_pct`` of its average entry."""
        share = Decimal(str(self._strategy.config.risk.trade.max_loss_pct))
        average = Decimal(str(position.avg_px_open))
        return average * (1 - share if position.is_long else 1 + share)

    def _price_without_atr(self, ctx: PairContext, position: Position) -> Decimal | None:
        """The bound, if the stop is one that needs an ATR; else what is configured has a
        price, or is no stop at all."""
        s = self._strategy
        if s.config.risk.trade.stop_loss.method != "atr":
            return None
        bound = self.loss_bound(position)
        s.log.error(
            f"[{ctx.pair}] stop_loss_fallback_max_loss: no ATR to place the stop with; it "
            f"goes to the max_loss_pct bound at {bound} and stays there",
            color=LogColor.RED,
        )
        return bound

    def repair_price(self, ctx: PairContext, position: Position) -> Decimal | None:
        """Where a stop that is missing goes, in exchange mode; None for where an entry
        without an ATR would put it (``submit_stop_loss``).

        Where a stop of this position still rests, there (of several the one the market
        reaches first); otherwise where the last one was: after a move to break-even that is
        the entry price. Only a position none is known of gets a newly computed one, sized
        with the ATR as it is now. That may be further away than at the entry, so it is held
        to the ``max_loss_pct`` bound."""
        s = self._strategy
        resting = [
            Decimal(str(order.trigger_price))
            for order in map(s.cache.order, ctx.order_tracker.sl_order_ids)
            if order is not None and order.is_open
        ]
        nearest = max if position.is_long else min
        if resting:
            return nearest(resting)
        last = ctx.last_stop
        if last is not None and last.opened_ns == int(position.ts_opened):
            return last.price
        atr = protection_atr(ctx)
        direction = SignalDirection.ENTER_LONG if position.is_long else SignalDirection.ENTER_SHORT
        price = s._order_calculator.calculate_stop_loss(
            ctx.position_tracker.first_entry_price, direction, atr
        )
        if price is None or s.config.risk.trade.stop_loss.method != "atr":
            return price
        held = nearest(price, self.loss_bound(position))
        s.log.error(
            f"[{ctx.pair}] stop_loss_fallback_atr: no stop of this position is known; it is "
            f"placed at {held} with the ATR as it is now ({atr})"
            + ("" if held == price else ", held to the max_loss_pct bound"),
            color=LogColor.RED,
        )
        return held

    def remember_stop(self, ctx: PairContext, order: Order) -> None:
        """What was sent or taken up last is what a lost stop is placed again at. One at the
        ``max_loss_pct`` bound is marked: what may be done for it depends on whether somebody
        wrote that number down."""
        s = self._strategy
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        if not positions or not s._mode.uses_exchange_sl:
            return
        position = positions[0]
        opened_ns, price = int(position.ts_opened), Decimal(str(order.trigger_price))
        last = ctx.last_stop
        at_bound = price == self._bound_on_tick(ctx, position) or (
            last is not None and last == LastStop(opened_ns, price, at_loss_bound=True)
        )
        ctx.last_stop = LastStop(opened_ns, price, at_loss_bound=at_bound)
        if at_bound:
            ctx.order_tracker.mark_at_loss_bound(order.client_order_id)

    def _bound_on_tick(self, ctx: PairContext, position: Position) -> Decimal | None:
        instrument = self._strategy.cache.instrument(ctx.instrument_id)
        if instrument is None:
            return None
        return align_stop_price_to_tick(
            self.loss_bound(position),
            Decimal(str(instrument.price_increment)),
            OrderSide.SELL if position.is_long else OrderSide.BUY,
        )

    def submit_take_profit(
        self,
        ctx: PairContext,
        signal: Signal,
        *,
        quantity: Quantity | Decimal | None = None,
        atr: Decimal | None = None,
        price: Decimal | None = None,
    ) -> None:
        """Submit take profit order(s) for a specific pair.

        ``atr`` and ``price`` are for a caller that owns no entry (``take_profits``): the
        ATR to size a single take-profit with, and the price to place it at instead of a
        computed one."""
        s = self._strategy
        entry_price = ctx.position_tracker.first_entry_price
        if entry_price <= 0:
            return

        tp_config = s.config.risk.trade.take_profit
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        position = positions[0] if positions else None
        if position is None:
            return

        entry_atr = atr if atr is not None else ctx.position_tracker.pending_entry_atr

        if tp_config.method == "scaled" and tp_config.scaled:
            orders = cast(TakeProfitSubmitter, ctx.tp_submitter).create_scaled_orders(
                instrument_id=ctx.instrument_id,
                signal=signal,
                entry_price=entry_price,
                position=position,
                scaled_config=tp_config.scaled,
                tags=self._signal_tags(ctx),  # TP order carries signal_id tag
                quantity=quantity,
            )
            for order in orders:
                ctx.order_tracker.add_tp_order(order.client_order_id, order.quantity)
                if not self.dispatch_take_profit(ctx, order):
                    continue
                self._link_order_to_signal(order, ctx)
                s.log.info(
                    f"[{ctx.pair}] TAKE_PROFIT: scaled (id={order.client_order_id})",
                    color=LogColor.GREEN,
                )
        else:
            sl_price = s._order_calculator.calculate_stop_loss(
                entry_price, signal.direction, entry_atr
            )

            single_order = cast(TakeProfitSubmitter, ctx.tp_submitter).create_single_order(
                instrument_id=ctx.instrument_id,
                signal=signal,
                entry_price=entry_price,
                atr=entry_atr,
                stop_loss=sl_price,
                position=position,
                tags=self._signal_tags(ctx),  # TP order carries signal_id tag
                quantity=quantity,
                price=price,
            )
            if single_order:
                ctx.order_tracker.add_tp_order(single_order.client_order_id, single_order.quantity)
                s._take_profits.placed(ctx, position, single_order)
                if not self.dispatch_take_profit(ctx, single_order):
                    return
                self._link_order_to_signal(single_order, ctx)
                s.log.info(
                    f"[{ctx.pair}] TAKE_PROFIT: submitted (id={single_order.client_order_id})",
                    color=LogColor.GREEN,
                )

    def submit_safety_stop_loss(
        self,
        ctx: PairContext,
        signal: Signal,
        *,
        quantity: Quantity | Decimal | None = None,
    ) -> None:
        """Submit exchange safety net stop loss for a specific pair (hybrid mode only)."""
        s = self._strategy
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        position = positions[0] if positions else None
        if position is None:
            return

        if position.avg_px_open is None:
            return

        max_loss_pct = Decimal(str(s.config.risk.trade.max_loss_pct))
        sl_price = self.loss_bound(position)

        # Build via the StopLossSubmitter shared primitive (side-aware tick alignment +
        # reduce-only), eliminating hand-rolled order_factory.stop_market inconsistency.
        order = cast(StopLossSubmitter, ctx.sl_submitter).create_order_from_price(
            instrument_id=ctx.instrument_id,
            side=OrderSide.SELL if position.is_long else OrderSide.BUY,
            quantity=position.quantity if quantity is None else quantity,
            stop_price=sl_price,
            tags=self._signal_tags(ctx),  # safety SL order carries signal_id tag
        )
        if order is None:
            return

        protected_quantity = position.quantity if quantity is None else quantity
        ctx.order_tracker.add_exchange_sl_order(order.client_order_id, protected_quantity)
        if not self._dispatch_protection(ctx, order, "Safety stop-loss"):
            return
        self._link_order_to_signal(order, ctx)
        s.log.info(
            f"[{ctx.pair}] SAFETY SL: {order.trigger_price} ({max_loss_pct * 100:.1f}%) "
            f"(id={order.client_order_id})",
            color=LogColor.RED,
        )

    def submit_native_trailing(
        self,
        ctx: PairContext,
        signal: Signal,
        *,
        quantity: Quantity | Decimal | None = None,
    ) -> Order | None:
        """Submit an exchange-managed trailing stop for native_trailing mode.

        The TrailingStopMarketOrder is itself the venue-managed protective stop:
        no separate tick SL and no emulated order. It is tracked as the exchange
        SL so the sweep / recovery paths treat it as protective.

        Returns the submitted order, or None when no position exists or the
        submitter rejects the config (fail-fast — out-of-range trailing_pct).
        """
        s = self._strategy
        # Protection-path failures must be logged loudly (never silent); only the
        # normal "no position" case stays silent.
        if ctx.native_trailing_submitter is None:
            s.log.error(
                f"[{ctx.pair}] NATIVE_TRAILING: submitter not initialized — cannot protect "
                f"position (check sl_tp_mode wiring)",
                color=LogColor.RED,
            )
            return None

        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        position = positions[0] if positions else None
        if position is None:
            return None  # no position — nothing to protect (normal, silent)

        entry_price_raw = position.avg_px_open
        if entry_price_raw is None:
            s.log.error(
                f"[{ctx.pair}] NATIVE_TRAILING: position has no avg_px_open — cannot derive "
                f"activation price; position left UNPROTECTED",
                color=LogColor.RED,
            )
            return None
        entry_price = Decimal(str(entry_price_raw))

        trailing_cfg = s.config.risk.trade.stop_loss.trailing

        order = ctx.native_trailing_submitter.create_order(
            instrument_id=ctx.instrument_id,
            signal=signal,
            entry_price=entry_price,
            position=position,
            trailing_cfg=trailing_cfg,
            tags=self._signal_tags(ctx),  # signal_id tag
            quantity=quantity,
        )
        if order:
            # Track as the exchange-managed protective stop (sweep/recovery aware)
            protected_quantity = position.quantity if quantity is None else quantity
            ctx.order_tracker.add_exchange_sl_order(order.client_order_id, protected_quantity)
            if not self._dispatch_protection(ctx, order, "Native trailing stop"):
                return None
            self._link_order_to_signal(order, ctx)
            s.log.info(
                f"[{ctx.pair}] NATIVE_TRAILING: submitted exchange-managed trailing stop "
                f"(id={order.client_order_id})",
                color=LogColor.RED,
            )
        else:
            # fail-fast (out-of-range trailing_pct) left the OPEN position with NO
            # protective trailing stop -- this must be logged loudly, never silent;
            # the submitter already logged the specific rejection reason at error level.
            s.log.error(
                f"[{ctx.pair}] NATIVE_TRAILING: submitter rejected config — open position "
                f"has NO protective trailing stop. Verify trailing_pct in [0.001, 0.10].",
                color=LogColor.RED,
            )
        return order
