"""Bar-driven signal execution component.

Holds the per-bar signal execution cluster: submitting entry/exit orders from an
actionable signal, managing stop loss / break-even for open positions, and
cancelling a stale pending entry order before a new one. Injects a strategy
reference and reaches ``cache`` / ``log`` / ``config`` / ``submit_order`` /
``cancel_order`` / ``cancel_all_orders`` plus ``_mode`` / ``_capital_allocator`` /
``_risk_manager`` / ``_sltp_coordinator`` / ``_order_signal_map`` through it.

The ``_process_bar`` pipeline stays on the Strategy class as the orchestration layer;
it delegates the signal-execution steps (entry/exit/manage) to this component.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING, cast

from custos_toolkit.position.dust import below_tradable_minimum, floor_to_step
from custos_toolkit.signals.types import Signal, SignalDirection
from nautilus_trader.common import LogColor
from nautilus_trader.model import Bar, ClientOrderId

from custos_toolkit_nautilus.adapter.coordinators.entry_reservation import unowned_entry_orders
from custos_toolkit_nautilus.adapter.coordinators.execution import live_exit_pending
from custos_toolkit_nautilus.adapter.execution import ExecutionManager
from custos_toolkit_nautilus.adapter.orders import _CLOSE_INFLIGHT_TIMEOUT_NS
from custos_toolkit_nautilus.adapter.protective_replacement import RunEnvironment
from custos_toolkit_nautilus.adapter.runtime_types import Indicator, Order
from custos_toolkit_nautilus.adapter.signal_correlation import (
    make_signal_tag,
    make_target_delivery_tag,
)
from custos_toolkit_nautilus.adapter.sizing import quantity_from_notional
from custos_toolkit_nautilus.adapter.spot_inventory import read_tradable_minimum, size_spot_exit
from custos_toolkit_nautilus.adapter.strategy_core import (
    CloseAttempt,
    decide_order_form,
    plan_close_attempt,
    read_cash_account,
)

if TYPE_CHECKING:
    from nautilus_trader.model import Position

    from custos_toolkit_nautilus.adapter.pair_context import PairContext
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy


# How long an entry waits for the position on the other side to be closed. The close is a
# market order and normally fills within a second. After 30 seconds without an answer the
# runner no longer counts on an order either, and the price the signal was about is gone.
ENTRY_AFTER_CLOSE_SECS = 30


@dataclass(frozen=True, slots=True)
class EntryAfterClose:
    """An entry on the other side, waiting for the open position to be closed.

    It lives in this process only: after a restart nothing opens a position on a signal
    from before it."""

    signal: Signal
    size: Decimal
    bar: Bar
    expires_ns: int
    # The closes on their way when it began to wait. While one is unanswered it may still
    # trade, also when something else has closed the position.
    close_order_ids: tuple[ClientOrderId, ...] = ()


@dataclass(frozen=True, slots=True)
class EntryPlan:
    """An entry that has passed every check of the strategy's own.

    ``reserved_capital`` is already spent by the time this exists: the allocator is
    the planning's last gate, and passing it takes the money. The commit phase owns
    returning it if the order gate refuses the order before it reaches the venue.
    """

    order: Order
    size: Decimal
    order_type: str
    signal_id: str | None
    reserved_capital: Decimal


_SEVERAL_SAID_EVERY_NS = 3_600 * 1_000_000_000


class SignalExecutionCoordinator:
    """Bar-driven signal execution path (entry / exit / manage).

    Dependencies are reached through ``self._strategy``.
    """

    def __init__(self, strategy: NautilusTradingStrategy) -> None:
        self._strategy = strategy

    def _cancel_pending_entry_order(self, ctx: PairContext) -> bool:
        """
        Cancel any pending entry order for this pair.

        Called at the start of execute_entry_for_pair() to ensure that
        when signals change (e.g., ENTER_LONG → ENTER_SHORT), the previous
        pending entry order is cancelled before submitting a new one.

        Note: We don't clear the tracker here - wait for on_order_canceled
        or on_order_cancel_rejected events to clean up. This handles the
        race condition where the order fills on the exchange before our
        cancel request arrives.

        Returns True while the previous entry is still live, i.e. the venue has not
        answered it yet, or its cancel has been requested but not confirmed. The
        tracker holds one entry identity, so submitting a replacement in that window
        would overwrite the old order's identity while it can still fill.
        """
        s = self._strategy
        entry_order_id = ctx.order_tracker.entry_order_id
        if entry_order_id is None:
            return False

        order = s.cache.order(entry_order_id)

        # The venue has not answered yet: the order may still be accepted and fill, and a
        # cancel sent now could reach the venue before the order does. Wait for the answer.
        if order and order.is_inflight and not order.is_open:
            return True

        # If order is still open, send cancel request
        if order and order.is_open:
            s.cancel_order(order)
            s.log.info(
                f"[{ctx.pair}] Cancelling pending entry order: {entry_order_id}",
                color=LogColor.YELLOW,
            )
            # Don't clear tracker here - wait for on_order_canceled or on_order_cancel_rejected
            return True

        # Order is not open (already filled/cancelled) - clear tracker immediately
        # This handles the case where fill event arrived before we tried to cancel
        ctx.order_tracker.clear_entry_order()
        return False

    def execute_entry_for_pair(
        self, ctx: PairContext, signal: Signal, size: Decimal, bar: Bar
    ) -> None:
        """Execute entry trade for a specific pair.

        Two phases: decide, then commit. Everything the strategy can refuse this entry for
        lives in :meth:`_plan_entry`, which only reads. What the runner's order gate
        refuses is settled in :meth:`_commit_entry`.

        With a position open on the other side, that position is closed first and the entry
        follows its close (:meth:`enter_after_close`).
        """
        ctx.entry_after_close = None  # the newest signal decides
        positions = self.positions_for_pair(ctx)
        if positions and positions[0].is_long != (signal.direction == SignalDirection.ENTER_LONG):
            self._close_before_entering(ctx, signal, size, bar)
            return
        plan = self._plan_entry(ctx, signal, size, bar)
        if plan is None:
            return
        self._commit_entry(ctx, signal, bar, plan)

    def _close_before_entering(
        self, ctx: PairContext, signal: Signal, size: Decimal, bar: Bar
    ) -> None:
        """Close the position a new entry is against, and leave the entry waiting for it.

        One order that closes and opens would open the old position's size on top whenever
        the old stop fired first. Two orders cannot: the close only reduces, and the entry is
        sent when there is nothing left to close, with its own size. The old position keeps
        its stop until it is closed. What is known now to refuse the entry leaves the old
        position alone; what refuses it after the close leaves the account flat."""
        s = self._strategy
        if s._mode.uses_strategy_stops:
            s.log.warning(
                f"[{ctx.pair}] sl_tp_mode=strategy does not close a position for an entry; "
                "exit the open position before entering the other side",
                color=LogColor.YELLOW,
            )
            return
        if (
            self._entry_is_held(ctx)
            or self._a_position_lacks_its_stop(ctx, besides=True)
            or not self._has_a_size(ctx, signal, size)
        ):
            return
        wanted = signal.amount if signal.amount is not None else size
        if s._capital_allocator and wanted > (
            s._capital_allocator.get_available_capital(ctx.pair) + ctx.allocated_capital
        ):
            s.log.warning(
                f"[{ctx.pair}] Capital for size={wanted:.4f} is not there even with the open "
                "position closed; skipping entry",
                color=LogColor.YELLOW,
            )
            return
        now_ns = s.clock.timestamp_ns()
        expires_ns = now_ns + ENTRY_AFTER_CLOSE_SECS * 1_000_000_000
        if signal.timestamp is not None and signal.max_lag is not None:
            expires_ns = min(expires_ns, signal.timestamp + signal.max_lag * 1_000_000_000)
        leaving = Signal(
            direction=(
                SignalDirection.EXIT_SHORT
                if signal.direction == SignalDirection.ENTER_LONG
                else SignalDirection.EXIT_LONG
            ),
            price=signal.price,
            pair=ctx.pair,
            metadata={
                key: value for key, value in (signal.metadata or {}).items() if key == "_signal_id"
            },
        )
        # Waiting before the close is sent: its fill can arrive during the call.
        ctx.entry_after_close = EntryAfterClose(signal, size, bar, expires_ns)
        if not self._close_position(ctx, leaving, bar):
            ctx.entry_after_close = None
            return
        if ctx.entry_after_close is not None:
            ctx.entry_after_close = replace(
                ctx.entry_after_close, close_order_ids=tuple(ctx.order_tracker.close_order_ids)
            )
            s.log.info(
                f"[{ctx.pair}] {signal.direction.name} waits until the open position is closed",
                color=LogColor.YELLOW,
            )

    def _live(self) -> bool:
        declaration = getattr(self._strategy, "run_declaration", None)
        return declaration is not None and declaration.environment is RunEnvironment.LIVE

    def enter_after_close(self, ctx: PairContext) -> None:
        """Send the entry that waited for the position on the other side to be closed.

        Called when the position has closed, whatever closed it, and when an order of this
        instrument has ended without a fill. Nothing is sent while a part of the position is
        left or a close is unanswered."""
        s = self._strategy
        waiting = ctx.entry_after_close
        if waiting is None or ctx.spot_release is not None:
            return
        closes = (s.cache.order(order_id) for order_id in waiting.close_order_ids)
        if any(self._live() if order is None else not order.is_closed for order in closes):
            return
        ctx.entry_after_close = None
        what = f"[{ctx.pair}] {waiting.signal.direction.name}"
        if self.positions_for_pair(ctx):
            s.log.warning(
                f"{what} is dropped: the close has ended and a position is still open",
                color=LogColor.YELLOW,
            )
            return
        if s._shutdown_position_policy is not None:
            return
        if s.clock.timestamp_ns() > waiting.expires_ns:
            s.log.warning(
                f"{what} is dropped: closing the position took longer than the signal is good "
                "for. The account stays flat",
                color=LogColor.YELLOW,
            )
            return
        # The close has changed the balance and booked a result: ask the risk limits again.
        plan = (
            self._plan_entry(ctx, waiting.signal, waiting.size, waiting.bar)
            if s._entry_gates_pass(ctx, waiting.bar, waiting.signal.direction)
            else None
        )
        if plan is None:
            s.log.warning(
                f"{what} is refused after the position was closed. The account stays flat",
                color=LogColor.YELLOW,
            )
            return
        self._commit_entry(ctx, waiting.signal, waiting.bar, plan)

    def positions_for_pair(self, ctx: PairContext) -> list[Position]:
        """Use the same position ownership rules for bar signals and tick exits."""
        s = self._strategy
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        if len(positions) == 1:
            # Keep the handoff of a sole position without a strategy attribution.
            owner = getattr(positions[0], "strategy_id", None)
            if owner is None or str(owner) == "EXTERNAL":
                return positions
        return [position for position in positions if position.strategy_id == s.strategy_id]

    def holds_several_positions(self, ctx: PairContext) -> bool:
        """Whether this strategy has more than one position open on the instrument, said at
        once and every hour.

        The toolkit follows one position for each instrument, as a one-way account has. A
        second one, as on an account in hedge mode, gets no stop, take profit or exit here, so
        no entry goes out until somebody has closed one of them. Another strategy's position
        on the same instrument, as in a backtest of both, is none of this one's."""
        s = self._strategy
        own = self.positions_for_pair(ctx)
        if len(own) < 2:
            ctx.several_positions_said_ns = None
            return False
        now_ns = s.clock.timestamp_ns()
        said_ns = ctx.several_positions_said_ns
        if said_ns is None or now_ns - said_ns >= _SEVERAL_SAID_EVERY_NS:
            ctx.several_positions_said_ns = now_ns
            held = ", ".join(f"{position.side} {position.quantity}" for position in own)
            s.log.error(
                f"[{ctx.pair}] several_positions {held}: the toolkit follows one position for "
                "each instrument. New entries are paused. Review the positions and their "
                "protective orders before resuming.",
                color=LogColor.RED,
            )
        return True

    def _entry_is_held(self, ctx: PairContext) -> bool:
        """Whether the runner, available funds or an earlier order holds the entry."""
        s = self._strategy
        if self.holds_several_positions(ctx):
            return True  # said there
        if self._live() and not self.positions_for_pair(ctx) and live_exit_pending(s, ctx, None):
            s.log.warning(f"[{ctx.pair}] Holding entry until the earlier order has settled")
            return True
        # Cancel any previous pending entry order before submitting new one
        if self._cancel_pending_entry_order(ctx):
            # The order or its cancel is unconfirmed. Entering now would point the single
            # tracked identity at the new order while the old one can still fill --
            # that fill would then look external and receive no protection. The signal
            # is re-evaluated every bar, so this waits rather than forfeits.
            s.log.warning(
                f"[{ctx.pair}] Holding this entry until the previous order's "
                "answer or cancellation arrives",
                color=LogColor.YELLOW,
            )
            return True

        unowned = unowned_entry_orders(s, ctx)
        if unowned:
            s.log.error(
                f"[{ctx.pair}] Holding this entry: {len(unowned)} entry order(s) from before "
                "the start can still fill and are not followed "
                f"({', '.join(str(order.client_order_id) for order in unowned)}); cancel them "
                "at the venue",
                color=LogColor.RED,
            )
            return True

        if ctx.spot_release is not None:
            s.log.warning(
                f"[{ctx.pair}] Holding this entry: an exit is taking the stops down",
                color=LogColor.YELLOW,
            )
            return True

        if s.new_exposure_held:
            s.log.warning(
                f"[{ctx.pair}] Holding this entry: the runner lets nothing out that adds "
                "exposure until it knows what became of an earlier order",
                color=LogColor.YELLOW,
            )
            return True
        # Sizing happens after the signal gate. An explicit signal amount can
        # override even a zero size. Recheck before reserving capital or
        # closing a protected position for a reversal.
        if s._equity_provider.entry_balance() <= 0:
            s.log.warning(
                f"[{ctx.pair}] Holding this entry: no confirmed positive free quote balance",
                color=LogColor.YELLOW,
            )
            return True
        return False

    def _a_position_lacks_its_stop(self, ctx: PairContext, *, besides: bool = False) -> bool:
        """Whether a position lacks its stop: until it has one nothing new is opened.
        ``besides``: other than this pair's own, which is about to be closed."""
        s = self._strategy
        if not s._unprotected.any(besides=ctx if besides else None):
            return False
        s.log.warning(
            f"[{ctx.pair}] Holding this entry: a position waits for its stop",
            color=LogColor.YELLOW,
        )
        return True

    def _has_a_size(self, ctx: PairContext, signal: Signal, size: Decimal) -> bool:
        """A computed size <= 0 (e.g. fixed_risk with no valid stop-loss, or check_limits
        below min_order_size) must not become an exchange-rejected make_qty(0)."""
        final_size = signal.amount if signal.amount is not None else size
        if final_size > 0:
            return True
        self._strategy.log.warning(
            f"[{ctx.pair}] computed entry size <= 0 ({final_size}); skipping entry",
            color=LogColor.YELLOW,
        )
        return False

    def _plan_entry(
        self, ctx: PairContext, signal: Signal, size: Decimal, bar: Bar
    ) -> EntryPlan | None:
        """Decide whether this entry goes out, and how big. Reads only.

        Returns ``None`` when anything refuses (having logged why). The one thing
        here that is not a pure read is the capital allocation at the end: it is the
        last gate, and passing it takes the money.

        Signal Override Layer:
            - signal.amount: Overrides the calculated size
            - signal.order_type: Overrides config order_type
            - signal.order_price_offset: Used for limit order price offset
        """
        s = self._strategy
        if self._entry_is_held(ctx) or self._a_position_lacks_its_stop(ctx):
            return None

        # Check position limits
        pos_config = s.config.position
        if pos_config.limits.max_total_positions:
            if len(s.cache.positions_open()) >= pos_config.limits.max_total_positions:
                s.log.warning(f"[{ctx.pair}] Max open positions reached")
                return None

        if not self._has_a_size(ctx, signal, size):
            return None
        # Signal Override: amount > calculated size
        final_size = signal.amount if signal.amount is not None else size

        # Signal Override: order_type > config
        order_type = signal.order_type or s.config.trading.order_type

        # Signal Override: order_price_offset for limit orders
        price_offset = signal.order_price_offset

        # Propagate signal_id through order tags
        _tags = None
        _sig_id = cast(str | None, signal.metadata.get("_signal_id") if signal.metadata else None)
        if _sig_id:
            _tags = [make_signal_tag(_sig_id)]
        target_delivery_id = signal.metadata.get("target_delivery_id") if signal.metadata else None
        if target_delivery_id is not None:
            if not isinstance(target_delivery_id, str):
                s.log.warning(f"[{ctx.pair}] Refusing malformed external target delivery ID")
                return None
            try:
                target_tag = make_target_delivery_tag(target_delivery_id)
            except ValueError:
                s.log.warning(f"[{ctx.pair}] Refusing malformed external target delivery ID")
                return None
            _tags = [*_tags, target_tag] if _tags else [target_tag]

        # Use context's execution_manager
        execution_manager = cast(ExecutionManager, ctx.execution_manager)
        order = execution_manager.create_entry_order(
            instrument_id=ctx.instrument_id,
            signal=signal,
            size=final_size,
            bar=bar,
            order_type=order_type,
            price_offset=price_offset,
            tags=_tags,
        )
        if order is None:
            return None

        # Reserve the capital before recording anything. allocate() returning False is
        # a refusal -- the pair tier or the total cash cannot cover this size -- and
        # submitting anyway spends capital the allocator has not granted, while leaving
        # the context claiming a reservation the allocator never made.
        if s._capital_allocator and not s._capital_allocator.allocate(ctx.pair, final_size):
            s.log.warning(
                f"[{ctx.pair}] Capital allocation refused for size={final_size:.4f} "
                f"(available={s._capital_allocator.get_available_capital(ctx.pair):.4f}); "
                "skipping entry",
                color=LogColor.YELLOW,
            )
            return None

        return EntryPlan(
            order=order,
            size=final_size,
            order_type=order_type,
            signal_id=_sig_id,
            reserved_capital=final_size,
        )

    def _commit_entry(self, ctx: PairContext, signal: Signal, bar: Bar, plan: EntryPlan) -> None:
        """Put a decided entry into the world. Only the runner's order gate may refuse it."""
        s = self._strategy
        order = plan.order
        final_size = plan.size
        order_type = plan.order_type
        _sig_id = plan.signal_id

        # Use context's position_tracker
        before = ctx.position_tracker.entry_state()
        ctx.position_tracker.record_entry(Decimal(str(bar.close)), final_size)

        # Track allocated capital for correct release on position close
        ctx.allocated_capital += final_size

        # Store entry ATR
        atr = cast(Indicator | None, ctx.indicators.get("atr"))
        entry_atr = Decimal(str(atr.value)) if atr and atr.initialized else None
        ctx.position_tracker.set_pending_signal(signal, entry_atr)

        dispatched = cast(bool | None, s.submit_order(order))
        if dispatched is False:
            # The local gate refused it: nothing reached the venue, so nothing was
            # entered and nothing was spent. The exit path already reads this
            # refusal; leaving the entry path to record a position for an order
            # that does not exist would strand the reservation until restart.
            if s._capital_allocator:
                s._capital_allocator.release(ctx.pair, final_size)
            ctx.allocated_capital = max(ctx.allocated_capital - final_size, Decimal("0"))
            ctx.position_tracker.clear_pending_signal()
            # With a position open the attempt must not count as one more entry into it.
            ctx.position_tracker.restore_entry_state(before)
            if not self.positions_for_pair(ctx):
                ctx.position_tracker.reset()
            s.log.warning(
                f"[{ctx.pair}] ENTRY was refused locally before dispatch; "
                f"returned the {final_size:.4f} it had reserved",
                color=LogColor.YELLOW,
            )
            return

        # Persist order→signal mapping (MARKET orders lose tags after fill in cache)
        if _sig_id:
            s._order_signal_map[str(order.client_order_id)] = _sig_id
        # Record the open-position signal id so subsequent SL/TP orders link to this signal
        ctx.active_signal_id = _sig_id

        # Track the entry order ID + direction for potential cancellation if the signal
        # changes (direction lets a trend gate tell this entry from a stale opposite one).
        entry_side = 1 if signal.direction == SignalDirection.ENTER_LONG else -1
        ctx.order_tracker.set_entry_order(
            order.client_order_id,
            entry_side,
            reserved_capital=final_size,
            order_quantity=order.quantity,
        )

        s.log.info(
            f"[{ctx.pair}] ENTRY: {signal.direction.name} | "
            f"size={final_size:.4f} | order_type={order_type}",
            color=LogColor.BLUE,
        )

    def execute_exit_for_pair(self, ctx: PairContext, signal: Signal, bar: Bar) -> None:
        """Execute exit trade for a specific pair."""
        ctx.entry_after_close = None  # the newest signal wants out, and nothing after it
        self._close_position(ctx, signal, bar)

    def _close_position(self, ctx: PairContext, signal: Signal, bar: Bar) -> bool:
        """Close the open position, or the part the signal names. Whether a close is on its
        way now."""
        s = self._strategy
        positions = self.positions_for_pair(ctx)
        position = positions[0] if positions else None
        if position is None or position.is_closed:
            return False

        live = self._live()
        if live and (
            len(positions) != 1
            or signal.direction
            != (SignalDirection.EXIT_LONG if position.is_long else SignalDirection.EXIT_SHORT)
        ):
            s.log.warning(f"[{ctx.pair}] Exit does not match a single current position")
            return False

        # In-flight gate: the exit is a market IOC order, but its fill event lags back to
        # the local cache, so within that window the decoupled reversal-EXIT path (which
        # emits an exit every bar while the position is open) could re-submit the same
        # close. The gate (together with reduce_only on a margin account) caps it to one
        # close in flight per position, shared with the tick exit path.
        now_ns = s.clock.timestamp_ns()
        if not ctx.order_tracker.can_submit_close(now_ns):
            # A cooldown is not an outstanding order. A reversal can wait
            # only for an identifiable close, never for an unrelated stop.
            return not live or (
                ctx.order_tracker.close_is_on_its_way(now_ns)
                and bool(ctx.order_tracker.close_order_ids)
            )

        execution_manager = cast(ExecutionManager, ctx.execution_manager)
        # A cash account closes with a plain order: it cannot sell what it does not hold,
        # and spot venues refuse reduce-only. Everywhere else:
        #
        # Reduce-only is the protective default. A venue that specifically refused that
        # form while the position is genuinely open (Binance's demo engine does) will
        # refuse it again, so the escape hatch is a plain order of the position's size.
        #
        # Two limits keep the hatch from becoming the hazard it protects against, because
        # a plain order can open a reverse position rather than close anything:
        #   - it needs positive evidence that reduce-only itself was refused, not merely a
        #     rejection that was not recognised as a server error;
        #   - it is one attempt per position. Later bars keep emitting an exit while the
        #     position looks open, and re-sending a plain order on each of them is how a
        #     stale view turns into a new position.
        cash_account = read_cash_account(s.cache, ctx.instrument_id, s.log.warning)
        if live and not cash_account and live_exit_pending(s, ctx, position):
            return False
        attempt = plan_close_attempt(
            reduce_only_refused=ctx.order_tracker.reduce_only_refused,
            plain_close_submitted=ctx.order_tracker.plain_close_submitted,
        )
        if attempt is CloseAttempt.PLAIN_ALREADY_SPENT and not cash_account:
            # This path runs once per bar, so unlike the one-shot containment paths it
            # sends nothing rather than falling back to the refused form -- re-sending on
            # every bar is the flood shape, and the plain form is not an option twice.
            s.log.warning(
                f"[{ctx.pair}] The single plain close for this position has already been "
                f"submitted; not re-sending. If the position is still open, its state at "
                f"the venue needs a look rather than another order",
            )
            return False
        form = decide_order_form(cash_account=cash_account, attempt=attempt)
        size = Decimal(str(position.quantity))
        price: Decimal | None = None
        if signal.amount is not None:
            # A scale-out: the amount is a quote notional, as on entry, converted at
            # this bar's close. An amount that covers the position closes it.
            instrument = s.cache.instrument(ctx.instrument_id)
            if instrument is None:
                s.log.error(f"Instrument not found: {ctx.instrument_id}")
                return False
            price = Decimal(str(bar.close))
            asked = floor_to_step(
                quantity_from_notional(instrument, signal.amount, price),
                instrument.size_increment.as_decimal(),
            )
            if asked < size:
                refusal = below_tradable_minimum(asked, read_tradable_minimum(instrument), price)
                if refusal is not None:
                    s.log.warning(
                        f"[{ctx.pair}] exit_amount_not_sent amount={signal.amount} "
                        f"price={price} quantity={asked} reason=below_minimum_{refusal}"
                    )
                    return False
                size = asked
        if cash_account:
            if s._spot_release.begin(ctx, size, lambda: self._close_position(ctx, signal, bar)):
                return True
            # The venue sells from the free base balance, which a fee taken in base
            # leaves below the rounded position; the remainder held before the run is
            # not this exit's to sell.
            sized = size_spot_exit(
                s.cache,
                ctx.instrument_id,
                size,
                ctx.spot_reserved_remainder,
                # A strategy may price the signal with bar.close, a NautilusTrader Price,
                # which Signal leaves as it is; its text is the exact decimal.
                Decimal(str(signal.price)) if price is None else price,
            )
            sized.announce(ctx.pair, warning=s.log.warning, info=s.log.info)
            if sized.refused:
                return False
            size = sized.quantity
        order = execution_manager.create_exit_order(
            instrument_id=ctx.instrument_id,
            signal=signal,
            size=size,
            reduce_only=form.reduce_only,
        )
        if order:
            _sig_id = cast(
                str | None, signal.metadata.get("_signal_id") if signal.metadata else None
            )
            # Registered before dispatch so a report that races back finds its owner. A
            # runner's order gate may send the order on only once less is held.
            ctx.order_tracker.add_close_order(order.client_order_id)
            s._exit_order_built(order)
            # A refusal can install a longer cooldown inside submit_order.
            ctx.order_tracker.mark_closing(now_ns, _CLOSE_INFLIGHT_TIMEOUT_NS)
            dispatched = cast(bool | None, s.submit_order(order))
            if dispatched is False:
                if ctx.order_tracker.close_is_on_its_way(now_ns):
                    ctx.order_tracker.clear_closing()
                ctx.order_tracker.remove_order(order.client_order_id)
                s.log.warning(
                    f"[{ctx.pair}] EXIT was refused locally before dispatch; "
                    "the close attempt remains available",
                )
                return False
            if _sig_id:
                s._order_signal_map[str(order.client_order_id)] = _sig_id
            if form.spends_hatch:
                ctx.order_tracker.mark_plain_close_submitted()
                s.log.warning(
                    f"[{ctx.pair}] Closing without reduce_only: the venue refused the "
                    f"reduce-only form for this position; size={position.quantity} taken from "
                    f"the open position. This is the one plain attempt",
                )
            s.log.info(
                f"[{ctx.pair}] EXIT: {signal.direction.name} | size={size}",
                color=LogColor.MAGENTA,
            )
            return True
        return False

    def manage_positions_for_pair(self, ctx: PairContext, bar: Bar) -> None:
        """Manage stop loss and take profit for open positions of a specific pair."""
        s = self._strategy
        positions = self.positions_for_pair(ctx)
        position = positions[0] if positions else None
        if position is None or position.is_closed:
            return

        trade_risk = s.config.risk.trade
        current_price = Decimal(str(bar.close))

        # Check trailing stop and break-even
        entry_price = ctx.position_tracker.first_entry_price
        if (
            trade_risk.stop_loss.break_even.enabled
            and entry_price > 0
            and not ctx.break_even_applied
            # native_trailing's TrailingStopMarketOrder is itself a dynamic stop;
            # adding a break-even stop_market on top would be untracked (reduce-only
            # capacity risk) and conflict with native_trailing semantics.
            and s._mode.allows_break_even
        ):
            reached = s._risk_manager.should_move_to_break_even(
                entry_price,
                current_price,
                position.is_long,
                trade_risk.stop_loss.break_even.activation_pct,
            )
            in_profit = (current_price > entry_price) == position.is_long
            if reached or (ctx.break_even_due and in_profit):
                ctx.break_even_due = self._break_even_would_be_refused(ctx)
                if not ctx.break_even_due:
                    s._sltp_coordinator.move_stop_to_break_even(ctx, position, entry_price)

    def _break_even_would_be_refused(self, ctx: PairContext) -> bool:
        """Whether moving the stop now would take it down with nothing in its place.

        The old stop is cancelled first and still counts against the position while that is
        under way. On a cash account the new one is a plain sale, so for that moment it is
        one that adds exposure, and the runner refuses it while it holds those back."""
        s = self._strategy
        if not s.new_exposure_held:
            return False
        return read_cash_account(s.cache, ctx.instrument_id, s.log.warning) is not False
