"""Tick-driven execution component.

Holds the tick-monitor execution path: routing trade/quote ticks to the correct
pair context, and executing the exit actions the tick monitor produces (partial
exits and full position closes with close-flood protection).
Injects a strategy reference and reaches ``cache`` / ``log`` / ``clock`` /
``order_factory`` / ``submit_order`` / ``close_position`` plus ``_mode`` /
``_get_context_from_instrument`` / ``_sltp_coordinator`` through it.

The nautilus tick callbacks (``on_core_trade_tick`` / ``on_core_quote_tick``)
stay on the Strategy class -- the core dispatches them by name -- their thin
shells delegate the body to this component's ``handle_*`` methods.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, cast

from custos_toolkit.position.dust import floor_to_step
from nautilus_trader.common import LogColor
from nautilus_trader.model import OrderSide, OrderType, QuoteTick, TimeInForce, TradeTick

from custos_toolkit_nautilus.adapter.coordinators.trade_event_handler import protection_atr
from custos_toolkit_nautilus.adapter.orders import (
    _CLOSE_INFLIGHT_TIMEOUT_NS,
    is_reduce_only_stop,
    minimum_scaled_quantity,
)
from custos_toolkit_nautilus.adapter.protective_replacement import RunEnvironment
from custos_toolkit_nautilus.adapter.spot_inventory import size_spot_exit
from custos_toolkit_nautilus.adapter.strategy_core import build_close_order, read_order_form

if TYPE_CHECKING:
    from custos_toolkit_nautilus.adapter.pair_context import PairContext
    from custos_toolkit_nautilus.adapter.tick_monitor import ExitAction
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy

    from ..runtime_types import Position


def live_exit_pending(
    strategy: NautilusTradingStrategy,
    ctx: PairContext,
    position: Position | None,
    *,
    cancel_take_profit: bool = False,
    scaled: bool = False,
) -> bool:
    """An outstanding market exit can outlive the clock gate or a restart.

    A bar signal leaves resting profit targets to their normal lifecycle. A
    full tick exit can request cancellation of its own limits. Neither path
    withdraws a protective stop or assumes a missing close has finished.
    """
    tracker = ctx.order_tracker
    tracked = set(tracker.close_order_ids)
    targets = set(tracker.tp_order_ids)
    pending = False
    seen = set()
    for orders in (
        strategy.cache.orders_open(instrument_id=ctx.instrument_id),
        strategy.cache.orders_inflight(instrument_id=ctx.instrument_id),
        strategy.cache.orders_emulated(instrument_id=ctx.instrument_id),
    ):
        for order in orders:
            oid = order.client_order_id
            if oid in seen or order.is_closed:
                continue
            seen.add(oid)
            if is_reduce_only_stop(order):
                continue
            # Other levels of this ladder reserve their own shares.
            if (
                scaled
                and ctx.tick_monitor is not None
                and ctx.tick_monitor.carries_level_order(oid)
            ):
                continue
            if order.order_type == OrderType.LIMIT and oid in targets:
                if cancel_take_profit:
                    pending = True
                    if (
                        order.strategy_id == strategy.strategy_id
                        and order.is_open
                        and not order.is_pending_cancel
                    ):
                        strategy.cancel_order(order)
                continue
            # A recovered plain market close no longer has a tracker entry.
            # A flat cache cannot assign the order to a side of the old position.
            reducing_side = position is None or order.side == (
                OrderSide.SELL if position.is_long else OrderSide.BUY
            )
            if (
                oid in tracked
                or oid in targets
                or (order.order_type == OrderType.MARKET and reducing_side)
                or (
                    order.is_reduce_only
                    and (cancel_take_profit or order.order_type != OrderType.LIMIT)
                )
            ):
                pending = True
    for oid in tracked - seen:
        cached = strategy.cache.order(oid)
        if cached is None or not cached.is_closed:
            return True
    return pending


class ExecutionCoordinator:
    """Tick-monitor execution path.

    Dependencies are reached through ``self._strategy``.
    """

    def __init__(self, strategy: NautilusTradingStrategy) -> None:
        self._strategy = strategy

    def handle_trade_tick(self, tick: TradeTick) -> None:
        """Handle trade tick - route to correct pair context."""
        s = self._strategy
        ctx = s._get_context_from_instrument(tick.instrument_id)
        if ctx is None:
            return

        # native_trailing/exchange: SL/TP is venue-managed, no tick-path exit
        if not s._mode.uses_tick_monitor:
            return

        if not self._monitors("trade"):
            return

        if not ctx.tick_monitor or not ctx.tick_monitor.is_active:
            return

        self._drain_exit_actions(ctx, Decimal(str(tick.price)))

    def handle_quote_tick(self, tick: QuoteTick) -> None:
        """Handle quote tick - route to correct pair context."""
        s = self._strategy
        ctx = s._get_context_from_instrument(tick.instrument_id)
        if ctx is None:
            return

        # native_trailing/exchange: SL/TP is venue-managed, no tick-path exit
        if not s._mode.uses_tick_monitor:
            return

        if not self._monitors("quote"):
            return

        if not ctx.tick_monitor or not ctx.tick_monitor.is_active:
            return

        mid_price = (Decimal(str(tick.bid_price)) + Decimal(str(tick.ask_price))) / 2
        self._drain_exit_actions(ctx, mid_price)

    def _monitors(self, stream: str) -> bool:
        """Whether tick monitoring is configured to read this stream.

        Pricing subscribes trades and quotes whatever the tick config says, so a tick
        arriving here says nothing about whether the strategy asked to exit on it. A
        strategy monitoring trades must not take profit at a quote's mid, and one with
        monitoring switched off must not take profit at all.
        """
        tick_config = self._strategy._get_tick_monitoring_config()
        return tick_config.enabled and tick_config.tick_type in (stream, "both")

    def _drain_exit_actions(self, ctx: PairContext, price: Decimal) -> None:
        """Execute every exit the monitor has at this price, not just the first.

        One tick can clear several scaled levels at once. A price that spikes
        through two targets and falls straight back is exactly what a scaled exit
        is for, and a level left behind there is only revisited if price stays
        above its target -- which, after that kind of move, it does not.

        Only partial exits loop. A full close ends the position, and the fixed and
        trailing checks carry no per-level state, so asking them again at the same
        price would never stop.

        Termination does not rest on the level state advancing. A level whose lot
        could not be sent is handed back to ARMED on purpose -- that is how a
        refused dispatch stays retryable -- and it would be offered again on the
        very next turn of this loop. Each level therefore gets one turn per tick,
        counted here; the retry belongs to the next tick, not to this one.
        """
        s = self._strategy
        monitor = ctx.tick_monitor
        if monitor is None:
            return
        if monitor.lacks_atr:
            atr = protection_atr(ctx)
            if atr is not None:
                monitor.give_atr(atr)
                s.log.info(
                    f"[{ctx.pair}] take_profit_atr={atr}: taken now, the position had none",
                    color=LogColor.CYAN,
                )
        minimum = Decimal(0)
        if monitor.uses_scaled_exits:
            # If both submit and the cache read failed, the lot may have
            # reached the venue. Keep its reservation until the cache answers.
            tracker = ctx.order_tracker
            for oid in tracker.tp_order_ids:
                if not tracker.submission_unknown(oid) or not monitor.carries_level_order(oid):
                    continue
                try:
                    cached = s.cache.order(oid)
                except Exception:  # noqa: BLE001 - still not safe to resubmit
                    return
                tracker.submission_judged(oid)
                if cached is None:
                    tracker.remove_order(oid)
                    monitor.release_level_order(oid)
            instrument = s.cache.instrument(ctx.instrument_id)
            if instrument is None:
                return
            minimum = minimum_scaled_quantity(instrument)
        offered: set[int] = set()
        while True:
            positions = s._signal_execution_coordinator.positions_for_pair(ctx)
            if len(positions) != 1 or positions[0].is_closed:
                return
            action = monitor.check(price, quantity_step=minimum)
            if action is None:
                return
            if action.level is not None:
                if action.level in offered:
                    # Asking cost something: check() marks the level pending. This
                    # turn is not going to execute it, so hand it back before
                    # leaving, or it sits pending and no later tick offers it again.
                    monitor.release_level(action.level)
                    return
                offered.add(action.level)
            self._execute_exit_action_for_pair(ctx, action, positions[0])
            if not action.partial_pct:
                return

    def _execute_exit_action_for_pair(
        self, ctx: PairContext, action: ExitAction, position: Position
    ) -> None:
        """Execute exit action from tick monitor for a specific pair."""
        self._strategy.log.info(
            f"[{ctx.pair}] TICK EXIT: {action.exit_type} | {action.reason}",
            color=LogColor.MAGENTA,
        )

        if action.partial_pct:
            self._execute_partial_exit_for_pair(
                ctx, position, action.partial_pct, action.reason, action.level, action.price
            )
        else:
            self._execute_trailing_stop_exit_for_pair(ctx, action.price, action.reason)

    def _execute_partial_exit_for_pair(
        self,
        ctx: PairContext,
        position: Position,
        exit_pct: Decimal,
        reason: str,
        level: int | None = None,
        price: Decimal | None = None,
    ) -> None:
        """Execute partial position exit for a specific pair.

        A scaled level arrives here already marked pending. Every path that ends
        without a live order at the venue must hand the level back, or its quantity
        is never taken and no further tick will retry it.
        """
        s = self._strategy

        def abandon_level() -> None:
            if level is not None and ctx.tick_monitor is not None:
                ctx.tick_monitor.release_level(level)

        remaining = Decimal(str(position.quantity))
        if level is not None and ctx.tick_monitor is not None:
            raw_exit_qty = ctx.tick_monitor.planned_exit_quantity(level, remaining)
        else:
            raw_exit_qty = remaining * exit_pct
        # Never ask to reduce more than is held; the venue would refuse the lot.
        raw_exit_qty = min(raw_exit_qty, remaining)

        instrument = s.cache.instrument(ctx.instrument_id)
        if instrument is None:
            s.log.error(f"Instrument not found: {ctx.instrument_id}")
            abandon_level()
            return
        form = read_order_form(s.cache, ctx.instrument_id, s.log.warning)
        if (
            form.reduce_only
            and s.run_declaration is not None
            and s.run_declaration.environment is RunEnvironment.LIVE
        ):
            if not ctx.order_tracker.can_submit_close(s.clock.timestamp_ns()) or live_exit_pending(
                s, ctx, position, scaled=True
            ):
                abandon_level()
                return
            if ctx.tick_monitor is not None:
                free = remaining - ctx.tick_monitor.reserved_exit_quantity()
                if free <= 0:
                    abandon_level()
                    return
                raw_exit_qty = min(raw_exit_qty, free)
        if form.submitted:
            if s._spot_release.begin(
                ctx,
                min(raw_exit_qty, remaining),
                lambda: self._execute_partial_exit_for_pair(
                    ctx, position, exit_pct, reason, level, price
                ),
                abandon_level,
            ):
                return
            # A cash account: sell no more than is free above the starting remainder.
            sized = size_spot_exit(
                s.cache, ctx.instrument_id, raw_exit_qty, ctx.spot_reserved_remainder, price
            )
            sized.announce(ctx.pair, warning=s.log.warning, info=s.log.info)
            raw_exit_qty = sized.quantity
        size = floor_to_step(raw_exit_qty, instrument.size_increment.as_decimal())
        if size < minimum_scaled_quantity(instrument):
            abandon_level()
            return
        exit_qty = instrument.make_qty(size)

        order = s.order_factory.market(
            instrument_id=ctx.instrument_id,
            order_side=OrderSide.SELL if position.is_long else OrderSide.BUY,
            quantity=exit_qty,
            time_in_force=TimeInForce.IOC,
            reduce_only=form.reduce_only,
        )

        # The engine may deliver a fill or refusal inside submit_order.
        ctx.order_tracker.add_tp_order(order.client_order_id)
        if level is not None and ctx.tick_monitor is not None:
            ctx.tick_monitor.bind_level_order(level, order.client_order_id)
            ctx.tick_monitor.record_dispatch(level, Decimal(str(exit_qty)))

        if not s._sltp_coordinator.dispatch_take_profit(ctx, order):
            return

        s.log.info(
            f"[{ctx.pair}] PARTIAL EXIT: {reason} | qty={exit_qty} ({exit_pct * 100:.0f}%)",
            color=LogColor.MAGENTA,
        )

    def _execute_trailing_stop_exit_for_pair(
        self, ctx: PairContext, current_price: Decimal, reason: str
    ) -> None:
        """Execute full position exit (tick SL/TP/trailing) for a specific pair.

        Roots out reduce-only close flooding (-2022). Three layers of protection:
        1. In-flight / cooldown gate -- while a close is in flight or within the
           post-rejection backoff, do not re-send every tick.
        2. Leave live margin stops in place and wait for any competing exit.
           Other environments retain their cancel-before-close behavior.
        3. Submit one close and arm the in-flight gate.
        """
        s = self._strategy
        positions = s._signal_execution_coordinator.positions_for_pair(ctx)
        if len(positions) != 1 or positions[0].is_closed:
            return

        # Protection 1: in-flight / cooldown gate
        now_ns = s.clock.timestamp_ns()
        if not ctx.order_tracker.can_submit_close(now_ns):
            return

        position = positions[0]

        # A cash account sells nothing its stops hold: they come down first, and this is
        # called again once their coins are free.
        if s._spot_release.begin(
            ctx,
            Decimal(str(position.quantity)),
            lambda: self._execute_trailing_stop_exit_for_pair(ctx, current_price, reason),
        ):
            return

        form = read_order_form(s.cache, ctx.instrument_id, s.log.warning)
        live_margin = (
            form.reduce_only
            and s.run_declaration is not None
            and s.run_declaration.environment is RunEnvironment.LIVE
        )
        if live_margin:
            # Neither another tick nor a successful close is guaranteed. Keep
            # the guard until flat, including when the close is refused or partial.
            if live_exit_pending(s, ctx, position, cancel_take_profit=True):
                return
        else:
            protection = ctx.order_tracker.protection_order_ids
            resting = [
                o
                for o in s.cache.orders_open(instrument_id=ctx.instrument_id)
                if o.client_order_id in protection or o.is_reduce_only
            ]
            if resting:
                ctx.exit_expected_until_ns = now_ns + _CLOSE_INFLIGHT_TIMEOUT_NS
                s._sltp_coordinator.cancel_sl_tp_orders(ctx)
                s.log.info(
                    f"[{ctx.pair}] TICK EXIT pending: cancelling "
                    f"{len(resting)} resting protective order(s) before close",
                    color=LogColor.MAGENTA,
                )
                return

        # Protection 3: submit a single full-close order and arm the
        # in-flight gate. On a margin account that is the native close_position(),
        # which auto-reverses side, closes the full position.quantity, and is
        # idempotent for an already-closed position (is_closed_c); IOC is passed
        # explicitly (default GTC). A cash account's close carries no reduce-only flag,
        # and the runner's safety gate refuses a plain close_position, so it is built
        # and submitted as an order instead.
        if form.submitted:
            instrument = s.cache.instrument(ctx.instrument_id)
            if instrument is None:
                s.log.error(f"Instrument not found: {ctx.instrument_id}")
                return
            # Only a cash account reaches here (this path never spends the hatch), and
            # it sells no more than is free above the starting remainder.
            sized = size_spot_exit(
                s.cache,
                ctx.instrument_id,
                Decimal(str(position.quantity)),
                ctx.spot_reserved_remainder,
                current_price,
            )
            sized.announce(ctx.pair, warning=s.log.warning, info=s.log.info)
            if sized.refused:
                # Nothing to sell will not change by the next tick; hold off as long
                # as a close in flight would, rather than say this on every tick.
                ctx.order_tracker.set_close_cooldown(now_ns, _CLOSE_INFLIGHT_TIMEOUT_NS)
                return
            order = build_close_order(s.order_factory, instrument, position, form, sized.quantity)
            ctx.order_tracker.add_close_order(order.client_order_id)
            if cast(bool | None, s.submit_order(order)) is False:
                ctx.order_tracker.remove_order(order.client_order_id)
                s.log.warning(
                    f"[{ctx.pair}] TICK EXIT was refused locally before dispatch; "
                    "the close attempt remains available",
                )
                return
            ctx.order_tracker.mark_closing(now_ns, _CLOSE_INFLIGHT_TIMEOUT_NS)
        else:
            # A synchronous refusal may install a longer cooldown during dispatch.
            ctx.order_tracker.mark_closing(now_ns, _CLOSE_INFLIGHT_TIMEOUT_NS)
            s.close_position(position, time_in_force=TimeInForce.IOC, reduce_only=form.reduce_only)
        s.log.info(
            f"[{ctx.pair}] TICK EXIT: {reason} at {current_price}",
            color=LogColor.MAGENTA,
        )
