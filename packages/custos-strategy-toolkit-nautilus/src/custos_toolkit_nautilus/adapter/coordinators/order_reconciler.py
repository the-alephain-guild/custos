"""Order recovery / reconciliation / orphan cleanup / reject breaker component.

Holds the defense-in-depth order-protection cluster: restart position recovery,
exchange SL / native_trailing claim, per-bar orphan reconciliation sweep, and
severity-tiered reject breaker. Injects a strategy reference and reaches
``cache`` / ``clock`` / ``log`` / ``_contexts`` / ``_mode`` / ``cancel_all_orders`` /
``cancel_order`` / ``_order_signal_map`` /
``_get_context_from_instrument`` through it, plus SL/TP submission via
``_sltp_coordinator.submit_*``.

The nautilus event callbacks ``on_order_rejected`` / ``on_order_denied`` /
``on_order_cancel_rejected`` stay on the Strategy class (the engine dispatches them by name, the callback contract
requires them); their bodies delegate to this component's ``handle_*`` methods.
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal
from typing import TYPE_CHECKING

from custos_toolkit.risk.exchange_errors import (
    classify_rejection_reason,
    is_reduce_only_refusal,
    is_stop_passed,
)
from custos_toolkit.signals.types import Signal, SignalDirection
from nautilus_trader.common import LogColor
from nautilus_trader.model import (
    ClientOrderId,
    OrderCancelRejected,
    OrderDenied,
    OrderFilled,
    OrderRejected,
    OrderSide,
    OrderType,
)

from custos_toolkit_nautilus.adapter.coordinators.entry_reservation import (
    clear_settled_orders,
    release_unfilled_entry,
    unowned_entry_orders,
)
from custos_toolkit_nautilus.adapter.coordinators.rejection_triage import (
    RejectedOrderKind,
    classify_rejected_order,
)
from custos_toolkit_nautilus.adapter.coordinators.trade_event_handler import (
    observe_lifecycle,
    protection_atr,
)
from custos_toolkit_nautilus.adapter.entry_order_ids import EntryOrigin, entry_origin
from custos_toolkit_nautilus.adapter.orders import (
    _CLOSE_INFLIGHT_TIMEOUT_NS,
    STALE_SWEEP_RETRY_COOLDOWN_NS,
    is_stale_order,
)
from custos_toolkit_nautilus.adapter.protective_replacement import RunEnvironment
from custos_toolkit_nautilus.adapter.runtime_types import Order, Position
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode
from custos_toolkit_nautilus.adapter.spot_inventory import read_dust
from custos_toolkit_nautilus.adapter.strategy_core import (
    BlockReason,
    order_only_reduces,
    read_cash_account,
)

if TYPE_CHECKING:
    from custos_toolkit_nautilus.adapter.pair_context import PairContext
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy

# Backoff windows (ns) for the close-reject breaker.
# _CLOSE_REJECT_COOLDOWN_NS    — short backoff after a logical reject (-2022).
# _CLOSE_SERVER_ERROR_BACKOFF_NS — long breaker backoff for server errors / rate limits
#          (5xx/-1007/-1003/-1015), so we don't hammer a failing/throttled order
#          endpoint every 2s and burn the quota.
_CLOSE_REJECT_COOLDOWN_NS: int = 2_000_000_000  # 2s
_CLOSE_SERVER_ERROR_BACKOFF_NS: int = 60_000_000_000  # 60s
# Consecutive logical close-rejects (-2022 etc.) after which the strategy is paused for
# manual intervention. A position the venue can never reduce reaches this on the bar-driven
# reject path (~5 rejects ≈ a few minutes) and halts instead of spamming the venue forever.
_CLOSE_REJECT_HALT_THRESHOLD: int = 5
# Rate guard for the per-bar native_trailing protection rebuild
# (prevents a reject->rebuild->reject flood when the venue keeps rejecting).
_NATIVE_TRAILING_REBUILD_COOLDOWN_NS: int = 60_000_000_000  # 60s


class OrderReconciler:
    """Order recovery / reconciliation / orphan cleanup / reject breaker.

    Dependencies are reached through ``self._strategy``.
    """

    def __init__(self, strategy: NautilusTradingStrategy) -> None:
        self._strategy = strategy

    def recover_from_existing_positions(self) -> None:
        """Recover from existing positions on restart.

        For each open position:
        1. Restore position tracker state
        2. Restore tick monitor state (tick/hybrid mode)
        3. Check and recreate exchange SL orders if missing (exchange/hybrid mode)

        A position that is dust is left alone: no order can sell it, so it gets no
        protection, no tick monitoring and no exit.
        """
        s = self._strategy
        for ctx in s._contexts.values():
            pair = ctx.pair
            positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
            if not positions:
                continue

            position = positions[0]
            if position.is_closed:
                continue

            if self._holds_dust(ctx, position):
                continue

            # The position's lifecycle, as far as this run knows, begins here.
            observe_lifecycle(s, ctx)

            s.log.info(
                f"[{pair}] Recovering from existing position: "
                f"side={position.side}, qty={position.quantity}",
                color=LogColor.YELLOW,
            )

            # 1. Restore position tracker
            ctx.position_tracker.record_entry(
                Decimal(str(position.avg_px_open)), Decimal(str(position.quantity))
            )

            # 2. Restore tick monitor (tick/hybrid mode)
            if s._mode.uses_tick_monitor and ctx.tick_monitor:
                ctx.tick_monitor.init_position(
                    entry_price=Decimal(str(position.avg_px_open)),
                    is_long=position.is_long,
                    quantity=Decimal(str(position.quantity)),
                )
                # cache.bar is "the most recent"; cache.bars is newest-first, so
                # indexing the other end reads whatever is still in the buffer from
                # up to bar_capacity ago and restores protection against a price the
                # market left long ago.
                latest = s.cache.bar(ctx.bar_type)
                if latest is not None:
                    # Observe, do not check: the return value is discarded here, and a
                    # check would spend a scaled level on an exit nobody submits.
                    ctx.tick_monitor.observe(Decimal(str(latest.close)))

            # 3. Check and recreate exchange SL orders (exchange/hybrid mode)
            if s._mode.uses_exchange_sl:
                self.ensure_exchange_sl_exists(ctx, position)
                s._take_profits.maintain(ctx)

            # 4. Re-claim or resubmit exchange-managed trailing stop (native_trailing)
            if s._mode.uses_native_trailing:
                self.ensure_native_trailing_exists(ctx, position)

        # 5. Entry orders that still rest. They may fill at any moment from here on.
        for ctx in s._contexts.values():
            self._recover_resting_entries(ctx)

        # 6. Strategy-priced stops: every instrument is judged, one with no position too,
        # for what still rests of it
        if s._mode.uses_strategy_stops:
            s._protective_stops.recovery.recover()

    def _recover_resting_entries(self, ctx: PairContext) -> None:
        """Take up an entry order an earlier run left resting, or say that it cannot be.

        A restart begins with an empty tracker. An entry nobody follows would fill without
        protection at the fill, and the next signal would send a second one beside it. The
        newest is followed as if this run had sent it: its fill is protected, and the next
        entry withdraws it first.

        The engine books every order it finds on this instrument under this strategy, one
        placed by hand too, so whose an order is comes from its id (``entry_order_ids``):

        - One that this deployment provably made is followed.
        - One whose id has no form this toolkit gives was placed by somebody else. It is
          left alone: not followed, not withdrawn, and entries go on beside it.
        - One with the right form and no proof was sent by a version of this toolkit that
          left no mark, or by another deployment. It is not followed and not withdrawn
          either, but no entry goes out until it is gone (``unowned_entry_orders``): if it
          is this strategy's, an entry beside it is the same position twice, and if it is
          not, only somebody who looks at the account can say so.

        The tracker holds one, so a second order of this deployment is held for as well.
        """
        s = self._strategy
        entries = []
        for order in self._find_resting_entries(ctx):
            if entry_origin(s.order_factory, order.client_order_id) is not EntryOrigin.FOREIGN:
                entries.append(order)
                continue
            s.log.warning(
                f"[{ctx.pair}] Found an order this strategy did not place: {order.side} "
                f"{order.leaves_qty} {order.client_order_id}. It is left alone",
                color=LogColor.YELLOW,
            )
        if not entries:
            return
        cash_account = read_cash_account(s.cache, ctx.instrument_id, s.log.warning)
        own = [
            order
            for order in entries
            if entry_origin(s.order_factory, order.client_order_id) is EntryOrigin.OWN
        ]
        # Without a readable account a sale of what is held looks like an entry too.
        adopted = (
            max(own, key=lambda order: order.ts_init) if own and cash_account is not None else None
        )
        if adopted is not None:
            self._adopt_entry(ctx, adopted)
        unowned = [order for order in entries if order is not adopted]
        ctx.unowned_entry_order_ids.update(order.client_order_id for order in unowned)
        for order in unowned:
            s.log.error(
                f"[{ctx.pair}] Found an entry order from before the start that cannot be "
                f"followed: {order.side} {order.leaves_qty} {order.client_order_id}. No new "
                "entry goes out while it can still fill; cancel it at the venue",
                color=LogColor.RED,
            )

    def _find_resting_entries(self, ctx: PairContext) -> list[Order]:
        """The live orders booked under this strategy that could add exposure: neither what can
        only reduce, nor a plain order that closes no more than the position held."""
        s = self._strategy
        cash_account = read_cash_account(s.cache, ctx.instrument_id, s.log.warning)
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        held = Decimal(str(positions[0].quantity)) if positions else Decimal("0")
        closing_side = (
            None if not positions else OrderSide.SELL if positions[0].is_long else OrderSide.BUY
        )
        slot_stops = set(ctx.protective_slots.tracked_order_ids())
        return [
            order
            for order in (
                *s.cache.orders_open(instrument_id=ctx.instrument_id),
                *s.cache.orders_inflight(instrument_id=ctx.instrument_id),
            )
            if order.strategy_id == s.strategy_id
            and order.client_order_id not in slot_stops
            and not order_only_reduces(order, cash_account=cash_account, strategy_id=s.strategy_id)
            and not (order.side == closing_side and Decimal(str(order.leaves_qty)) <= held)
        ]

    def _adopt_entry(self, ctx: PairContext, order: Order) -> None:
        s = self._strategy
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        position = positions[0] if positions else None
        is_long = order.side == OrderSide.BUY
        filled = Decimal(str(order.filled_qty))
        # On the other side of the position the order closes it first: what it filled so far
        # and what is still held open no exposure of its own.
        offset = (
            filled + Decimal(str(position.quantity))
            if position is not None and position.is_long != is_long
            else Decimal("0")
        )
        ctx.order_tracker.set_entry_order(
            order.client_order_id,
            1 if is_long else -1,
            exposure_offset_quantity=offset,
            order_quantity=order.quantity,
        )
        if filled > 0:
            # The lots it already opened are the position protected above.
            ctx.order_tracker.record_entry_fill(filled)
            if position is None:
                ctx.order_tracker.rebase_entry_protection()
        price = getattr(order, "price", None) or getattr(order, "trigger_price", None)
        if price is None:
            latest = s.cache.bar(ctx.bar_type)
            price = None if latest is None else latest.close
        reference = Decimal("0") if price is None else Decimal(str(price))
        ctx.position_tracker.set_pending_signal(
            Signal(
                direction=(SignalDirection.ENTER_LONG if is_long else SignalDirection.ENTER_SHORT),
                price=reference,
            ),
            protection_atr(ctx),
        )
        if position is None and reference > 0:
            ctx.position_tracker.record_entry(reference, Decimal(str(order.leaves_qty)))
        s.log.warning(
            f"[{ctx.pair}] Following an entry order from before the start: {order.side} "
            f"{order.leaves_qty} of {order.quantity} {order.client_order_id}",
            color=LogColor.YELLOW,
        )

    def protect_unowned_fill(self, ctx: PairContext, event: OrderFilled) -> None:
        """An order not followed here filled: cover what it added now, not at the next bar,
        and leave word of it for the runner's alert.

        Strategy-priced slots have accounted the fill already, by what it did to the
        position."""
        s = self._strategy
        unowned_entry_orders(s, ctx)  # lets go of the one that is done
        quantity = Decimal(str(event.last_qty))
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        if not positions or positions[0].is_long != (event.order_side == OrderSide.BUY):
            return  # it took something away; what is left keeps its cover
        position = positions[0]
        filled = (event.client_order_id, ctx.instrument_id)
        if filled not in ctx.unfollowed_fills:
            ctx.unfollowed_fills.append(filled)
        s.log.error(
            f"[{ctx.pair}] Order {event.client_order_id}, which this strategy does not follow, "
            f"filled {quantity}; the position is {position.quantity} now",
            color=LogColor.RED,
        )
        if s._mode.uses_strategy_stops or self._holds_dust(ctx, position):
            return
        if ctx.position_tracker.entry_count == 0:
            ctx.position_tracker.record_entry(
                Decimal(str(position.avg_px_open)), Decimal(str(position.quantity))
            )
        if s._mode.uses_tick_monitor and ctx.tick_monitor:
            if ctx.tick_monitor.is_active:
                ctx.tick_monitor.extend_base(quantity)
            else:
                ctx.tick_monitor.init_position(
                    entry_price=Decimal(str(position.avg_px_open)),
                    is_long=position.is_long,
                    quantity=Decimal(str(position.quantity)),
                )
        if s._mode.uses_exchange_sl:
            self.ensure_exchange_sl_exists(ctx, position)
        if s._mode.uses_native_trailing:
            self.ensure_native_trailing_exists(ctx, position)

    def _holds_dust(self, ctx: PairContext, position: Position) -> bool:
        """Whether the position is dust, said when it is.

        Priced at the newest bar, so the minimum notional counts when there is one; a
        holding below the minimum quantity is dust with or without a price. Callers on
        the per-bar path ask after their rebuild cool-down, so this is said at most
        once a minute there.
        """
        s = self._strategy
        latest = s.cache.bar(ctx.bar_type)
        price = None if latest is None else Decimal(str(latest.close))
        dust = read_dust(
            s.cache, ctx.instrument_id, Decimal(str(position.quantity)), price, s.log.warning
        )
        if dust is None:
            return False
        s.log.info(
            f"[{ctx.pair}] dust_left_alone quantity={dust.quantity} "
            f"source={dust.quantity_source} reason={dust.reason} "
            f"minimum_quantity={dust.minimum.quantity} minimum_notional={dust.minimum.notional} "
            f"price={dust.price}: no order can sell it, so it gets no protection or exit",
            color=LogColor.YELLOW,
        )
        return True

    def ensure_exchange_sl_exists(self, ctx: PairContext, position: Position) -> None:
        """
        Ensure exchange stop loss order exists for the position.

        Checks if there's an existing SL order on the exchange for this position.
        If not found, creates a new one.

        For 'exchange' mode: Creates standard SL based on config
        For 'hybrid' mode: Creates safety net SL at max_loss_pct

        Args:
            ctx: PairContext for the trading pair
            position: The open position to protect
        """
        s = self._strategy
        # Check for existing SL orders on the exchange
        existing_sls = self.find_existing_sl_orders(ctx, position)

        newly_reclaimed = 0
        if existing_sls:
            # A partially filled entry owns one protective lot per fill. Reclaim
            # every matching order after restart, not only the first one, otherwise
            # close cleanup would orphan the remaining lots.
            for existing_sl in existing_sls:
                if s._mode is SLTPMode.HYBRID:
                    if existing_sl.client_order_id not in ctx.order_tracker.exchange_sl_order_ids:
                        newly_reclaimed += 1
                    ctx.order_tracker.add_exchange_sl_order(
                        existing_sl.client_order_id, existing_sl.quantity
                    )
                else:
                    if existing_sl.client_order_id not in ctx.order_tracker.sl_order_ids:
                        newly_reclaimed += 1
                    ctx.order_tracker.add_sl_order(
                        existing_sl.client_order_id, existing_sl.quantity
                    )
                    s._sltp_coordinator.remember_stop(ctx, existing_sl)
            if newly_reclaimed:
                s.log.info(
                    f"[{ctx.pair}] Reclaimed {newly_reclaimed} existing SL order lot(s)",
                    color=LogColor.GREEN,
                )

        exchange_managed = s._mode is SLTPMode.HYBRID
        protected_quantity = self.covered_quantity(ctx, exchange_managed=exchange_managed)
        missing_quantity = max(
            Decimal(str(position.quantity)) - protected_quantity,
            Decimal("0"),
        )
        if missing_quantity <= 0:
            return

        # No SL order, or partial-fill coverage is short: create only the missing
        # quantity. Never cancel/replace an accepted lot and introduce a protection gap.
        s.log.warning(
            f"[{ctx.pair}] SL protection short by {missing_quantity} - creating delta lot",
        )

        # Create a synthetic signal based on position direction
        direction = SignalDirection.ENTER_LONG if position.is_long else SignalDirection.ENTER_SHORT
        signal = Signal(direction=direction, price=Decimal(str(position.avg_px_open)))

        if s._mode is SLTPMode.HYBRID:
            s._sltp_coordinator.submit_safety_stop_loss(ctx, signal, quantity=missing_quantity)
            return

        # Exchange mode. The repair owns no entry of its own, so it hands the price to the
        # submitter directly. Writing a synthetic signal into the pending entry state
        # instead would overwrite the context of an entry that is still filling.
        placed = s._sltp_coordinator.submit_stop_loss(
            ctx,
            signal,
            quantity=missing_quantity,
            price=s._sltp_coordinator.repair_price(ctx, position),
        )
        if placed is None:
            s.log.error(
                f"[{ctx.pair}] Stop-loss repair produced no order; {missing_quantity} of "
                "the position remains unprotected",
                color=LogColor.RED,
            )

    def covered_quantity(self, ctx: PairContext, *, exchange_managed: bool) -> Decimal:
        """What the stops the tracker holds as protection still cover, as the cache has
        them now: a done order or one whose cancel is under way covers nothing, any other
        its open quantity. A modification not yet answered leaves the venue holding the
        quantity from before it, which is what the cache still says; counting nothing for
        it would add a whole duplicate stop on every repair. A stop the cache does not have
        yet is on its way with what it was sent for -- unless its submission raised while
        the cache could not be read: NautilusTrader caches an order before it sends it, so
        one the cache, readable now, does not have never left. It is let go and covers
        nothing, and the repair places the stop again."""
        tracker = ctx.order_tracker
        return self.open_quantity(
            ctx, tracker.exchange_sl_order_ids if exchange_managed else tracker.sl_order_ids
        )

    def open_quantity(self, ctx: PairContext, order_ids: Iterable[ClientOrderId]) -> Decimal:
        """What these tracked orders still have open, as ``covered_quantity`` counts it."""
        s = self._strategy
        tracker = ctx.order_tracker
        covered = Decimal("0")
        for order_id in order_ids:
            order = s.cache.order(order_id)
            if tracker.submission_unknown(order_id):
                if order is None:
                    tracker.remove_order(order_id)
                    s.log.warning(
                        f"[{ctx.pair}] protective order whose submission raised was never "
                        f"held (id={order_id}); its cover is released",
                        color=LogColor.YELLOW,
                    )
                    continue
                tracker.submission_judged(order_id)
            if order is None:
                covered += tracker.protection_quantity_for(order_id)
            elif not (order.is_closed or order.is_pending_cancel):
                covered += Decimal(str(order.leaves_qty))
        return covered

    def ensure_exchange_sl_protection(self, ctx: PairContext, *, in_shutdown: bool = False) -> None:
        """Repair of missing standard/hybrid stop coverage, once per bar and while a
        shutdown preserves the position. The rebuild interval holds on a bar; a shutdown
        paces its own repairs (``ShutdownRepair``) and does not wait for it."""
        s = self._strategy
        if not s._mode.uses_exchange_sl or ctx.spot_release is not None:
            return
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        if not positions:
            return
        self._prune_closed_protection(ctx, exchange_managed=s._mode is SLTPMode.HYBRID)
        position = positions[0]
        expected = Decimal(str(position.quantity))
        covered = self.covered_quantity(ctx, exchange_managed=s._mode is SLTPMode.HYBRID)
        if covered >= expected:
            return
        if not in_shutdown:
            now_ns = s.clock.timestamp_ns()
            if ctx.unprotected is not None or now_ns < ctx.exchange_sl_rebuild_deadline_ns:
                return
            ctx.exchange_sl_rebuild_deadline_ns = now_ns + _NATIVE_TRAILING_REBUILD_COOLDOWN_NS
        if self._holds_dust(ctx, position):
            return
        s.log.error(
            f"[{ctx.pair}] Exchange SL coverage {covered} is below position {expected} — "
            "rebuilding missing delta",
            color=LogColor.RED,
        )
        self.ensure_exchange_sl_exists(ctx, position)

    def find_existing_sl_order(self, ctx: PairContext, position: Position) -> Order | None:
        """Return the first matching stop for legacy single-order callers."""
        orders = self.find_existing_sl_orders(ctx, position)
        return orders[0] if orders else None

    def find_existing_sl_orders(self, ctx: PairContext, position: Position) -> list[Order]:
        """
        Find all existing stop-loss lots for the position on the exchange.

        Looks for:
        - Stop market orders that can only reduce (``order_only_reduces``: reduce-only,
          or on a cash account this strategy's own sell)
        - Matching instrument
        - Opposite side to position (SELL for long, BUY for short)

        Args:
            ctx: PairContext for the trading pair
            position: The open position

        Returns:
            Order object if found, None otherwise
        """

        return self._find_protective_orders(ctx, position, OrderType.STOP_MARKET)

    def ensure_native_trailing_exists(self, ctx: PairContext, position: Position) -> None:
        """Ensure an exchange-managed trailing stop exists for the position.

        After a restart, reconciliation re-discovers venue orders as EXTERNAL.
        If a protective TRAILING_STOP_MARKET is already open for this position,
        re-claim it; otherwise submit a fresh one (native_trailing recovery).
        """
        s = self._strategy
        existing_orders = self.find_existing_trailing_orders(ctx, position)
        newly_reclaimed = 0
        if existing_orders:
            for existing in existing_orders:
                if existing.client_order_id not in ctx.order_tracker.exchange_sl_order_ids:
                    newly_reclaimed += 1
                ctx.order_tracker.add_exchange_sl_order(existing.client_order_id, existing.quantity)
            if newly_reclaimed:
                s.log.info(
                    f"[{ctx.pair}] Reclaimed {newly_reclaimed} existing trailing stop lot(s)",
                    color=LogColor.GREEN,
                )

        protected_quantity = self.covered_quantity(ctx, exchange_managed=True)
        missing_quantity = max(
            Decimal(str(position.quantity)) - protected_quantity,
            Decimal("0"),
        )
        if missing_quantity <= 0:
            return

        s.log.warning(
            f"[{ctx.pair}] Trailing-stop protection short by {missing_quantity} - "
            "creating delta lot",
        )
        direction = SignalDirection.ENTER_LONG if position.is_long else SignalDirection.ENTER_SHORT
        signal = Signal(direction=direction, price=Decimal(str(position.avg_px_open)))
        s._sltp_coordinator.submit_native_trailing(ctx, signal, quantity=missing_quantity)

    def ensure_native_trailing_protection(
        self, ctx: PairContext, *, in_shutdown: bool = False
    ) -> None:
        """Per-bar self-heal: rebuild the trailing stop if an open position lost it.

        native_trailing's trailing order is reduce_only; when the venue rejects it,
        the generic on_order_rejected handler cancels + clears the tracker WITHOUT
        rebuilding, and the native tick/bar paths don't re-arm — leaving the open
        position unprotected. This reconciliation re-arms it,
        rate-guarded (``_NATIVE_TRAILING_REBUILD_COOLDOWN_NS``) so a venue that keeps
        rejecting cannot drive a reject->rebuild->reject flood. Runs every bar
        (including while paused — protection hygiene, same tier as the sweep). While a
        shutdown preserves the position it runs without that rate guard: the shutdown paces
        its own repairs (``ShutdownRepair``).
        """
        s = self._strategy
        if not s._mode.uses_native_trailing:
            return
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        if not positions:
            return

        self._prune_closed_protection(ctx, exchange_managed=True)
        position = positions[0]
        expected = Decimal(str(position.quantity))
        covered = self.covered_quantity(ctx, exchange_managed=True)
        if covered >= expected:
            return

        if not in_shutdown:
            now_ns = s.clock.timestamp_ns()
            if ctx.unprotected is not None or now_ns < ctx.native_trailing_rebuild_deadline_ns:
                return  # rate guard: still cooling down from a recent rebuild attempt
            ctx.native_trailing_rebuild_deadline_ns = now_ns + _NATIVE_TRAILING_REBUILD_COOLDOWN_NS
        if self._holds_dust(ctx, position):
            return
        s.log.error(
            f"[{ctx.pair}] NATIVE_TRAILING coverage {covered} is below position {expected} "
            "(reject/loss) — rebuilding missing delta",
            color=LogColor.RED,
        )
        self.ensure_native_trailing_exists(ctx, position)

    def _prune_closed_protection(
        self,
        ctx: PairContext,
        *,
        exchange_managed: bool,
    ) -> None:
        """Drop only terminal cached stops; unknown orders remain in-flight coverage."""
        s = self._strategy
        order_ids = (
            ctx.order_tracker.exchange_sl_order_ids
            if exchange_managed
            else ctx.order_tracker.sl_order_ids
        )
        for order_id in order_ids:
            order = s.cache.order(order_id)
            if order is not None and order.is_closed:
                ctx.order_tracker.remove_order(order_id)

    def find_existing_trailing_order(self, ctx: PairContext, position: Position) -> Order | None:
        """Return the first matching trailing stop for legacy single-order callers."""
        orders = self.find_existing_trailing_orders(ctx, position)
        return orders[0] if orders else None

    def find_existing_trailing_orders(self, ctx: PairContext, position: Position) -> list[Order]:
        """Find an open exchange-managed trailing stop for the position.

        Looks for a TRAILING_STOP_MARKET that can only reduce, on the protective side
        (SELL for long, BUY for short).
        """
        return self._find_protective_orders(ctx, position, OrderType.TRAILING_STOP_MARKET)

    def _find_protective_orders(
        self, ctx: PairContext, position: Position, order_type: OrderType
    ) -> list[Order]:
        """Open orders of this type that protect the position, tracked or not.

        After a restart the tracker is empty, so what identifies a protective order is
        what the venue records about it (``order_only_reduces``). On a cash account that
        is this strategy's own sell; another strategy's stop on the same account is not
        claimed, since its quantity protects a position that is not this one.
        """
        s = self._strategy
        cash_account = read_cash_account(s.cache, ctx.instrument_id, s.log.warning)
        strategy_id = s.strategy_id if cash_account else None
        expected_side = OrderSide.SELL if position.is_long else OrderSide.BUY
        return [
            order
            for order in s.cache.orders_open(instrument_id=ctx.instrument_id)
            if order.order_type == order_type
            and order.side == expected_side
            and order_only_reduces(order, cash_account=cash_account, strategy_id=strategy_id)
        ]

    def sweep_stale_orders_for_pair(self, ctx: PairContext) -> int:
        """Cancel stale (orphaned) orders that can only reduce, for this pair.

        Root cause: the reversal path's cancel_all_orders() is fire-and-forget -- when
        the venue call fails (e.g. a demo-fapi transport error) the old SL stays resting
        on the exchange while the tracker is already cleared, and Nautilus sends the
        strategy no cancel-failure event, so the orphan has no backstop. This method
        reconciles the open orders in the cache every bar and cancels the orders that
        can only reduce -- reduce-only, or on a cash account this strategy's own sells --
        which the strategy no longer claims.

        Returns:
            Number of cancel requests issued in this sweep.
        """
        s = self._strategy
        open_orders = s.cache.orders_open(instrument_id=ctx.instrument_id)
        if not open_orders:
            if ctx.stale_cancel_attempts:
                ctx.stale_cancel_attempts.clear()
            return 0

        tracker = ctx.order_tracker
        tracked_ids = {
            oid
            for oid in (
                *tracker.sl_order_ids,
                *tracker.exchange_sl_order_ids,
                tracker.entry_order_id,
                *tracker.tp_order_ids,
                *ctx.protective_slots.tracked_order_ids(),
            )
            if oid is not None
        }
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        position_is_long = positions[0].is_long if positions else None
        sl_is_tracked = bool(tracker.sl_order_ids or tracker.exchange_sl_order_ids)
        now_ns = s.clock.timestamp_ns()
        cash_account = read_cash_account(s.cache, ctx.instrument_id, s.log.warning)
        strategy_id = s.strategy_id if cash_account else None

        # Prune rate-guard entries for orders no longer open
        open_ids = {o.client_order_id for o in open_orders}
        for oid in list(ctx.stale_cancel_attempts):
            if oid not in open_ids:
                del ctx.stale_cancel_attempts[oid]

        cancelled = 0
        for order in open_orders:
            if not is_stale_order(
                order,
                position_is_long=position_is_long,
                tracked_ids=tracked_ids,
                sl_is_tracked=sl_is_tracked,
                now_ns=now_ns,
                cash_account=cash_account,
                strategy_id=strategy_id,
            ):
                continue
            if (
                not order.is_reduce_only
                and entry_origin(s.order_factory, order.client_order_id) is EntryOrigin.FOREIGN
            ):
                continue  # a sale placed by hand, which only the engine books under this one
            # rate guard — per-order cooldown between cancel attempts
            last_attempt = ctx.stale_cancel_attempts.get(order.client_order_id, 0)
            if now_ns - last_attempt < STALE_SWEEP_RETRY_COOLDOWN_NS:
                continue
            ctx.stale_cancel_attempts[order.client_order_id] = now_ns
            s.log.warning(
                f"[{ctx.pair}] Stale order sweep: cancelling orphaned "
                f"{order.side} {order.order_type} {order.client_order_id}",
            )
            s.cancel_order(order)
            cancelled += 1
        return cancelled

    def handle_order_rejected(self, event: OrderRejected) -> None:
        """Handle order rejected event.

        Break the tight loop when the venue rejects an order (e.g. Binance -2022
        ReduceOnly rejected):
        - rejected close order (reduce_only) -> set a reject backoff cooldown, turning
          per-tick resubmission into a controlled slow retry (the next submit is allowed
          only after the cooldown), so a single close fills once resting orders clear.
        - rejected entry order -> clear the entry tracker.

        The thin ``on_order_rejected`` shell on the Strategy owns the top-level
        try/except (a callback exception must not take down the strategy process); this
        method only carries the logic.
        """
        s = self._strategy
        ctx = s._get_context_from_instrument(event.instrument_id)
        if ctx is None:
            return

        order = s.cache.order(event.client_order_id)
        reason = str(event.reason) or "unknown"
        # A slot stop is reduce-only, so the classifier below would read it as a failed
        # close and cancel everything; it is settled on its own terms first.
        if s._mode.uses_strategy_stops and s._protective_stops.on_refused(
            ctx, event.client_order_id, reason
        ):
            s._order_signal_map.pop(str(event.client_order_id), None)
            return
        kind = classify_rejected_order(event.client_order_id, order, ctx.order_tracker)

        # A rejected order will never fill, so its signal link goes.
        s._order_signal_map.pop(str(event.client_order_id), None)

        if kind is RejectedOrderKind.TRACKED_STOP:
            # A protective lot is not an active close attempt. Cancel-all/clear here
            # would erase other accepted lots and a still-partially-filling entry.
            # Remove only the rejected lot; what is missing is placed again under a timer
            # and no entry goes out meanwhile (``coordinators.unprotected``).
            at_loss_bound = ctx.order_tracker.at_loss_bound(event.client_order_id)
            ctx.order_tracker.remove_order(event.client_order_id)
            ctx.native_trailing_rebuild_deadline_ns = 0
            ctx.exchange_sl_rebuild_deadline_ns = 0
            s._unprotected.refused(ctx, reason)
            s.log.error(
                f"[{ctx.pair}] Protective stop rejected ({reason}); preserving other "
                "protection and pending entry, holding new entries until it is placed",
                color=LogColor.RED,
            )
            if is_stop_passed(reason):
                s._unprotected.stop_was_passed(ctx, at_loss_bound=at_loss_bound, reason=reason)
            return

        if kind is RejectedOrderKind.TRACKED_TAKE_PROFIT:
            # A rejected profit-taking lot does not consume stop coverage and must not
            # enter the full-close -2022 escape path.
            ctx.order_tracker.remove_order(event.client_order_id)
            if ctx.tick_monitor is not None:
                # Nothing was taken, so the scaled level it carried is still owed.
                ctx.tick_monitor.release_level_order(event.client_order_id)
            s._take_profits.refused(ctx, reason)
            s.log.warning(
                f"[{ctx.pair}] Take-profit lot rejected ({reason}); stop coverage retained",
                color=LogColor.YELLOW,
            )
            return

        # Rejected active close order -> severity-tiered breaker: break the tight loop without
        # hammering a throttled endpoint.
        if kind is RejectedOrderKind.CLOSE:
            now_ns = s.clock.timestamp_ns()
            tier = classify_rejection_reason(reason)
            if tier == "server":
                # Server error / rate limit (5xx/-1007/-1003/-1015): long breaker backoff,
                # **no cancel_all** (don't keep pressuring a failing/throttled order
                # endpoint and burning quota). -1007 execution-status-unknown lands here
                # too -- during the long backoff NautilusTrader keeps reconciling the real
                # position state, avoiding a repeat close of an order that may have filled.
                ctx.order_tracker.set_close_cooldown(now_ns, _CLOSE_SERVER_ERROR_BACKOFF_NS)
                s.log.warning(
                    f"[{ctx.pair}] Close order rejected by venue "
                    f"(server/ratelimit: {reason}); circuit-breaking "
                    f"{_CLOSE_SERVER_ERROR_BACKOFF_NS // 1_000_000_000}s before retry",
                    color=LogColor.RED,
                )
            else:
                # Logical reject (-2022 etc.): clear venue orphans (leftover SL/TP that
                # reconciliation missed and the cache can't see fill the reduce capacity,
                # or on a cash account hold the base the close sells) + short backoff.
                # A refusal is not a commitment to retry. In live trading the next
                # tick may never come, so never trade away the position's stop
                # for room a later close might use. Explicit flatten is separate.
                # The breaker counts even unknown reasons. Only fresh, attributable
                # refusals of distinct reduce-only closes can justify losing cover.
                again = is_reduce_only_refusal(reason) and self._record_reduce_only_refusal(
                    ctx, order, event
                )
                if s._mode.uses_strategy_stops:
                    self._cancel_all_but_own_stops(ctx)
                    clear_settled_orders(s, ctx)
                elif again and not self._keeps_live_stops():
                    s.cancel_all_orders(ctx.instrument_id)
                    clear_settled_orders(s, ctx)
                    s._unprotected.withdrawn(
                        ctx,
                        exit_until_ns=now_ns
                        + _CLOSE_REJECT_COOLDOWN_NS
                        + _CLOSE_INFLIGHT_TIMEOUT_NS,
                    )
                else:
                    self._cancel_all_but_own_stops(ctx)
                    clear_settled_orders(s, ctx, keep_stops=True)
                ctx.order_tracker.set_close_cooldown(now_ns, _CLOSE_REJECT_COOLDOWN_NS)
                s.log.warning(
                    f"[{ctx.pair}] Close order rejected (logic: {reason}); "
                    f"cancelling what else rests (clear orphans) and backing off "
                    f"{_CLOSE_REJECT_COOLDOWN_NS // 1_000_000_000}s before retry",
                    color=LogColor.RED,
                )
                # A close the venue can never reduce keeps getting rejected every bar;
                # count consecutive logical rejects and halt once the threshold is hit, so
                # we stop spamming the venue and hand off to a human. The count survives the
                # clear() above and resets only on a confirmed close
                # (TradeEventHandler.handle_position_closed).
                ctx.order_tracker.record_close_reject()
                if ctx.order_tracker.close_reject_count >= _CLOSE_REJECT_HALT_THRESHOLD:
                    s.pause(BlockReason.REJECTIONS, ctx.instrument_id)
                    s.log.error(
                        f"[{ctx.pair}] Close order rejected "
                        f"{ctx.order_tracker.close_reject_count} consecutive times "
                        f"(likely un-reducible at venue); pausing strategy for manual "
                        f"intervention",
                        color=LogColor.RED,
                    )

        # Rejected entry order -> clear the tracker.
        if kind is RejectedOrderKind.ENTRY:
            release_unfilled_entry(s, ctx)
            ctx.order_tracker.clear_entry_order()
            ctx.position_tracker.clear_pending_signal()
            s.log.warning(
                f"[{ctx.pair}] Entry order rejected: {event.client_order_id} ({reason})",
                color=LogColor.RED,
            )

    def _record_reduce_only_refusal(
        self, ctx: PairContext, order: Order | None, event: OrderRejected
    ) -> bool:
        """Whether another distinct reduce-only close was refused for this position.

        It is only when exactly one position is open and the refused order was built after
        that position's lifecycle began, on the same local clock. A close of the position
        before, refused once the next one had opened, a refusal of a close of a position
        already gone (a venue refuses reduce-only on a flat position), and one of an order
        the cache cannot show prove nothing about this position: the next close keeps the
        reduce-only form, and a refusal of that one is this position's. In a backtest an
        order built in the same instant as the lifecycle began is not told apart from one
        built before."""
        s = self._strategy
        observe_lifecycle(s, ctx)
        positions = [
            position
            for position in s.cache.positions_open(instrument_id=ctx.instrument_id)
            if not position.is_closed
        ]
        started = ctx.order_tracker.lifecycle_start_ns
        if len(positions) != 1:
            why = f"open_positions={len(positions)}"
        elif order is None:
            why = "order_unreadable"
        elif not order.is_reduce_only or order.order_type not in (
            OrderType.MARKET,
            OrderType.LIMIT,
        ):
            why = "not_reduce_only_close"
        elif order.strategy_id != s.strategy_id or order.instrument_id != ctx.instrument_id:
            why = "different_strategy_or_instrument"
        elif order.side != (OrderSide.SELL if positions[0].is_long else OrderSide.BUY):
            why = "not_closing_side"
        elif started is None or int(order.ts_init) <= started:
            why = f"order_ts_init={int(order.ts_init)} lifecycle_start={started}"
        else:
            return ctx.order_tracker.record_reduce_only_refusal(event.client_order_id)
        s.log.warning(
            f"[{ctx.pair}] reduce_only_refusal_not_attributed order={event.client_order_id} "
            f"{why}: the refusal is not taken as evidence about the position held now; the "
            "existing refusal evidence is unchanged",
            color=LogColor.YELLOW,
        )
        return False

    def _keeps_live_stops(self) -> bool:
        s = self._strategy
        declaration = s.run_declaration
        return (
            declaration is not None
            and declaration.environment is RunEnvironment.LIVE
            and s.rests_exchange_protection()
        )

    def _cancel_all_but_own_stops(self, ctx: PairContext) -> None:
        """Cancel this strategy's open orders on the pair, except the stops it follows."""
        s = self._strategy
        tracker = ctx.order_tracker
        keep = {
            *ctx.protective_slots.order_ids(),
            *tracker.sl_order_ids,
            *tracker.exchange_sl_order_ids,
        }
        preserve = self._keeps_live_stops()
        for order in s.cache.orders_open(instrument_id=ctx.instrument_id):
            if order.strategy_id != s.strategy_id or order.client_order_id in keep:
                continue
            # During recovery the engine may see an accepted stop before the
            # tracker does. A failed close must not sweep that stop as an orphan.
            if (
                preserve
                and order.is_reduce_only
                and order.order_type
                in (
                    OrderType.STOP_MARKET,
                    OrderType.STOP_LIMIT,
                    OrderType.TRAILING_STOP_MARKET,
                    OrderType.TRAILING_STOP_LIMIT,
                )
            ):
                continue
            s.cancel_order(order)

    def handle_order_denied(self, event: OrderDenied) -> None:
        """Settle an order that was refused before it ever left the process.

        A denial and a rejection both mean the order will never fill, and each kind of
        order is settled the way its rejected counterpart is -- with two deliberate
        differences for a close. The order never reached the venue, so the denial says
        nothing about the venue's view of the position: it is not evidence that
        reduce-only itself was refused, and it does not arm the one plain attempt. Nor
        is it caused by resting orders crowding the position, so nothing is cancelled;
        cancelling everything would take live protection down with it.

        The thin ``on_order_denied`` shell on the Strategy owns the top-level try/except.
        """
        s = self._strategy
        ctx = s._get_context_from_instrument(event.instrument_id)
        if ctx is None:
            return

        order = s.cache.order(event.client_order_id)
        reason = str(event.reason) or "unknown"
        # A slot stop is reduce-only, so the classifier below would read it as a failed
        # close and cancel everything; it is settled on its own terms first.
        if s._mode.uses_strategy_stops and s._protective_stops.on_refused(
            ctx, event.client_order_id, reason
        ):
            s._order_signal_map.pop(str(event.client_order_id), None)
            return
        kind = classify_rejected_order(event.client_order_id, order, ctx.order_tracker)

        # A denied order will never fill, so its signal link goes.
        s._order_signal_map.pop(str(event.client_order_id), None)

        if kind is RejectedOrderKind.TRACKED_STOP:
            ctx.order_tracker.remove_order(event.client_order_id)
            ctx.native_trailing_rebuild_deadline_ns = 0
            ctx.exchange_sl_rebuild_deadline_ns = 0
            s._unprotected.refused(ctx, reason)
            s.log.error(
                f"[{ctx.pair}] Protective stop denied before dispatch ({reason}); "
                "preserving other protection and pending entry, holding new entries until "
                "it is placed",
                color=LogColor.RED,
            )
            return

        if kind is RejectedOrderKind.TRACKED_TAKE_PROFIT:
            ctx.order_tracker.remove_order(event.client_order_id)
            if ctx.tick_monitor is not None:
                # Nothing was taken, so the scaled level it carried is still owed.
                ctx.tick_monitor.release_level_order(event.client_order_id)
            s._take_profits.refused(ctx, reason)
            s.log.warning(
                f"[{ctx.pair}] Take-profit lot denied before dispatch ({reason}); "
                "stop coverage retained",
                color=LogColor.YELLOW,
            )
            return

        if kind is RejectedOrderKind.CLOSE:
            # The close is known dead, so the in-flight window gives way to the short
            # reject cool-down, and the denial counts towards the halt like a rejection.
            ctx.order_tracker.remove_order(event.client_order_id)
            ctx.order_tracker.set_close_cooldown(s.clock.timestamp_ns(), _CLOSE_REJECT_COOLDOWN_NS)
            ctx.order_tracker.record_close_reject()
            s.log.warning(
                f"[{ctx.pair}] Close order denied before dispatch ({reason}); backing off "
                f"{_CLOSE_REJECT_COOLDOWN_NS // 1_000_000_000}s before retry",
                color=LogColor.RED,
            )
            if ctx.order_tracker.close_reject_count >= _CLOSE_REJECT_HALT_THRESHOLD:
                s.pause(BlockReason.REJECTIONS, ctx.instrument_id)
                s.log.error(
                    f"[{ctx.pair}] Close order refused "
                    f"{ctx.order_tracker.close_reject_count} consecutive times; pausing "
                    "strategy for manual intervention",
                    color=LogColor.RED,
                )
            return

        if kind is RejectedOrderKind.ENTRY:
            release_unfilled_entry(s, ctx)
            ctx.order_tracker.clear_entry_order()
            ctx.position_tracker.clear_pending_signal()
            s.log.warning(
                f"[{ctx.pair}] Entry order denied before dispatch: "
                f"{event.client_order_id} ({reason})",
                color=LogColor.RED,
            )
            return

        s.log.warning(
            f"[{ctx.pair}] Order denied before dispatch: {event.client_order_id} ({reason}); "
            "not one this strategy tracks",
        )

    def settle_withheld(self, ctx: PairContext, order: Order) -> None:
        """Settle an order the strategy's own ``submit_order`` refused. Most callers were
        told and have undone what they noted; what is still tracked here belongs to one that
        was told the order went, by a runner's order gate that sent it on only now. A close
        counts no refusal and spends no attempt: nobody was asked."""
        tracker, order_id = ctx.order_tracker, order.client_order_id
        if tracker.entry_order_id == order_id:
            release_unfilled_entry(self._strategy, ctx)
            tracker.clear_entry_order()
            ctx.position_tracker.clear_pending_signal()
        if order_id in tracker.close_order_ids and not order.is_reduce_only:
            tracker.plain_close_withheld()
        tracker.remove_order(order_id)
        self._strategy._order_signal_map.pop(str(order_id), None)

    def handle_order_cancel_rejected(self, event: OrderCancelRejected) -> None:
        """
        Handle order cancel rejected event - clean up tracker anyway.

        This handles the race condition where an order is filled on the exchange
        before our cancel request arrives. The order is no longer pending, so
        we should clean up our tracker regardless.

        The thin ``on_order_cancel_rejected`` shell on the Strategy owns the top-level
        try/except; this method only carries the logic.
        """
        s = self._strategy
        ctx = s._get_context_from_instrument(event.instrument_id)
        if ctx is None:
            return
        if s._mode.uses_strategy_stops and s._protective_stops.on_cancel_refused(
            ctx, event.client_order_id, str(event.reason)
        ):
            return

        # A refused cancel is not evidence that the order is gone. It commonly means
        # exactly the opposite -- the venue would not cancel it because it is filling.
        # Ask the cache for the order's actual state instead of reading the refusal as
        # a disappearance: releasing ownership of an order that can still fill makes
        # our own fill arrive as an untracked one, and an untracked fill gets no
        # protection.
        order = s.cache.order(event.client_order_id)
        still_live = order is not None and not order.is_closed
        is_tracked_entry = (
            ctx.order_tracker.entry_order_id is not None
            and ctx.order_tracker.entry_order_id == event.client_order_id
        )

        if still_live:
            if is_tracked_entry:
                s.log.warning(
                    f"[{ctx.pair}] Entry order cancel refused while the order is still "
                    f"live: {event.client_order_id}, reason={event.reason}. Keeping "
                    "ownership so a later fill is recognised as ours",
                )
            return

        # Confirmed terminal: the order really is gone, so its signal link goes too.
        s._order_signal_map.pop(str(event.client_order_id), None)

        if is_tracked_entry:
            ctx.order_tracker.clear_entry_order()
            s.log.warning(
                f"[{ctx.pair}] Entry order cancel rejected (order no longer exists): "
                f"{event.client_order_id}, reason={event.reason}",
            )
