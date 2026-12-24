"""What becomes of a position without the stop it should have.

**Placing it again.** A stop the venue refuses, takes back or never answers, and one the
runner's order gate refuses, is placed again by a timer: at once if it was withdrawn, else 2,
10 and 30 seconds after it went missing, and every minute from then on. A bar may be an hour
away. While any position of the strategy waits for its stop no new one is opened; exits and
everything else go on, and the hold ends by itself once the venue holds the stop. Who runs
the strategy can ask what is missing (``unprotected``).

In ``strategy`` mode, where the strategy prices its stops, this is about the position-wide
one. Its own coordinator places it, no sooner than its cool-down allows; a withdrawn one after
that cool-down too, since whoever closes a position by hand cancels its stops first.

An order the venue has not answered counts as on its way for five seconds. Nothing is sent
from within an event: a runner's order gate learns of a cancelled stop only after the
strategy does (see ``spot_release``).

**When it stays without.** ``risk.trade.unprotected_close_after`` seconds after the stop went
missing, what no stop at the venue covers is closed at the market, reduce-only. 0, the
default, closes nothing. The time the runner's order gate refused the stops does not count: it
would refuse the close as well. Refused, the close is sent again, five times at most while
none of the position goes; from then on somebody has to look, which is said once, and placing
the stop goes on.

**When its price was passed.** A stop can be refused because the market is past its price
already: the loss it was to end is there. Placed again it is refused again, and the position
runs on without one. What that stop was for is then closed at the market, as the stop itself
would have done.

- It closes no more than what no other stop covers, and only reduces.
- Nothing is closed where the configuration says so (``close_if_passed``), nor for a stop at
  the ``max_loss_pct`` bound if nobody wrote that number down: a default closes nothing.
- A close that is refused is not sent again from here. The next repair places the stop, and
  if that is refused as passed too, comes back here.

In exchange and hybrid mode. A strategy that prices its own stops has this in
``protective_stops``. A native trailing stop is refused in the same words when the market is
past the price that activates it, which is a gain; nothing is closed for that.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from decimal import Decimal
from typing import TYPE_CHECKING, NamedTuple, cast

from custos_toolkit.risk.exchange_errors import classify_rejection_reason
from nautilus_trader.common import LogColor
from nautilus_trader.model import ClientOrderId, InstrumentId

from custos_toolkit_nautilus.adapter.orders import _CLOSE_INFLIGHT_TIMEOUT_NS
from custos_toolkit_nautilus.adapter.pair_context import Unprotected
from custos_toolkit_nautilus.adapter.coordinators.slot_quarantine import GUARD, REPAIR_COOLDOWN_NS
from custos_toolkit_nautilus.adapter.protective_slots import POSITION_SLOT
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode
from custos_toolkit_nautilus.adapter.spot_inventory import read_dust
from custos_toolkit_nautilus.adapter.spot_inventory import size_spot_exit
from custos_toolkit_nautilus.adapter.strategy_core import build_close_order, read_order_form

if TYPE_CHECKING:
    from custos_toolkit_nautilus.adapter.pair_context import PairContext
    from custos_toolkit_nautilus.adapter.runtime_types import Position
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy


_SECOND_NS = 1_000_000_000
# After an event, for everybody else who hears of it to have heard.
_AFTER_EVENT_NS = _SECOND_NS // 1000
# How long an order may go unanswered before its cover is doubted.
ANSWER_WAIT_NS = 5 * _SECOND_NS
# When it is placed again, counted from when it went missing, and how often after that.
RETRY_AT_NS = tuple(seconds * _SECOND_NS for seconds in (2, 10, 30))
RETRY_EVERY_NS = 60 * _SECOND_NS
# How often a position is closed for want of a stop while nothing of it goes.
_MOST_CLOSES = 5
# The least there is between two attempts at a venue that is overloaded.
_OVERLOADED_NS = 10 * _SECOND_NS
_ERROR_CODE = re.compile(r"-\d{4,5}\b")

REFUSED_BY_VENUE = "refused_by_venue"
REFUSED_BY_GATE = "refused_by_gate"
UNANSWERED = "unanswered"
WITHDRAWN = "withdrawn"
PRICE_UNAVAILABLE = "price_unavailable"
NOT_CONFIGURED = "not_configured"


class UnprotectedPosition(NamedTuple):
    """A position, or the part of one, that no stop at the venue covers."""

    instrument_id: str
    side: str  # "long" or "short"
    quantity: Decimal
    since_ns: int
    attempts: int
    reason: str
    code: str | None


def timer_name(ctx: PairContext) -> str:
    return f"unprotected-{ctx.instrument_id}"


class UnprotectedCoordinator:
    def __init__(self, strategy: NautilusTradingStrategy) -> None:
        self._strategy = strategy
        # Whether an attempt got as far as sending something, or trying to.
        self._tried = False

    # ---- what is missing -------------------------------------------------------------------

    def _stop_is_configured(self) -> bool:
        """Whether every position should have a stop at the venue."""
        s = self._strategy
        if s._mode is SLTPMode.EXCHANGE:
            return s.config.risk.trade.stop_loss.method in ("atr", "fixed")
        return s._mode is not SLTPMode.TICK

    def _stop_ids(self, ctx: PairContext) -> Iterable[ClientOrderId]:
        s, tracker = self._strategy, ctx.order_tracker
        if s._mode.uses_strategy_stops:
            return s._protective_stops.position_stop_ids(ctx)
        exchange = s._mode is SLTPMode.EXCHANGE
        return tracker.sl_order_ids if exchange else tracker.exchange_sl_order_ids

    def _held(self, ctx: PairContext) -> Position | None:
        positions: list[Position] = self._strategy.cache.positions_open(
            instrument_id=ctx.instrument_id
        )
        if not positions or self._strategy._spot_shorts.is_false(positions[0]):
            return None
        return positions[0]

    def _confirmed(self, ctx: PairContext) -> Decimal:
        """What the venue is known to hold stops for."""
        s = self._strategy
        if s._mode.uses_strategy_stops and s._checkpoint.is_quarantined(ctx):
            position = self._held(ctx)
            held = Decimal(0) if position is None else Decimal(str(position.quantity))
            return held - s._protective_stops.quarantine.uncovered(ctx, confirmed=True)
        cover = Decimal(0)
        for order in map(self._strategy.cache.order, self._stop_ids(ctx)):
            if order is not None and order.is_open and not order.is_pending_cancel:
                cover += Decimal(str(order.leaves_qty))
        return cover

    def _is_dust(self, ctx: PairContext, quantity: Decimal) -> bool:
        """Whether no order can sell it, so that no stop can cover it either."""
        s = self._strategy
        latest = s.cache.bar(ctx.bar_type)
        price = None if latest is None else Decimal(str(latest.close))
        return read_dust(s.cache, ctx.instrument_id, quantity, price, s.log.warning) is not None

    def any(self, *, besides: PairContext | None = None) -> bool:
        """Whether a position waits for its stop: nothing is added to the risk meanwhile."""
        return any(
            ctx.unprotected is not None and self._held(ctx) is not None
            for ctx in self._strategy._contexts.values()
            if ctx is not besides
        )

    def report(self) -> tuple[UnprotectedPosition, ...]:
        """What is missing now. Reads only. Nothing during a shutdown, which has its own
        account of it."""
        s = self._strategy
        if s._shutdown_position_policy is not None:
            return ()
        found = []
        for ctx in s._contexts.values():
            position = self._held(ctx)
            if position is None:
                continue
            quantity, state = Decimal(str(position.quantity)), ctx.unprotected
            if self._is_dust(ctx, quantity):
                continue
            if not self._stop_is_configured():
                state = Unprotected(int(position.ts_opened), NOT_CONFIGURED)
            else:
                quantity -= self._confirmed(ctx)
            if state is None or quantity <= 0:
                continue
            found.append(
                UnprotectedPosition(
                    instrument_id=str(ctx.instrument_id),
                    side="long" if position.is_long else "short",
                    quantity=quantity,
                    since_ns=state.since_ns,
                    attempts=state.attempts,
                    reason=state.reason,
                    code=state.code,
                )
            )
        return tuple(found)

    # ---- what happened to a stop -----------------------------------------------------------

    def refused(self, ctx: PairContext, reason: str) -> None:
        """The venue, or the engine on the way there, refused a stop."""
        now_ns = self._strategy.clock.timestamp_ns()
        state = self._missing_since(ctx, now_ns, REFUSED_BY_VENUE)
        code = _ERROR_CODE.search(reason)
        state.reason, state.code = REFUSED_BY_VENUE, None if code is None else code.group()
        state.next_try_ns = self._next_try_ns(state, now_ns)
        if classify_rejection_reason(reason) == "server":
            state.next_try_ns = max(state.next_try_ns, now_ns + _OVERLOADED_NS)

    @staticmethod
    def _next_try_ns(state: Unprotected, now_ns: int) -> int:
        due = (state.since_ns + after_ns for after_ns in RETRY_AT_NS)
        return next((at_ns for at_ns in due if at_ns > now_ns), now_ns + RETRY_EVERY_NS)

    def dispatched(self, ctx: PairContext, *, sent: bool) -> None:
        """A stop was sent, or the runner's order gate refused it."""
        self._tried = True
        now_ns = self._strategy.clock.timestamp_ns()
        if sent:
            ctx.stop_sent_ns = now_ns
            return
        state = self._missing_since(ctx, now_ns, REFUSED_BY_GATE)
        state.reason, state.code = REFUSED_BY_GATE, None
        state.counted_from_ns = now_ns
        state.next_try_ns = self._next_try_ns(state, now_ns)
        self.wake(ctx)

    def position_is_being_closed(self, instrument_id: InstrumentId) -> None:
        """A close is sent now, by whoever asked, its stops cancelled or not: they come back
        only if the position is still there after what a close may take."""
        ctx = self._strategy._get_context_from_instrument(instrument_id)
        if ctx is not None:
            now_ns = self._strategy.clock.timestamp_ns()
            ctx.exit_expected_until_ns = now_ns + _CLOSE_INFLIGHT_TIMEOUT_NS

    def withdrawn(self, ctx: PairContext, *, exit_until_ns: int) -> None:
        """Every order was cancelled, the stops too, for a close to find room: it has until
        ``exit_until_ns`` to be sent again before the stops come back."""
        if not self._stop_is_configured() or self._held(ctx) is None:
            return
        self._missing_since(ctx, self._strategy.clock.timestamp_ns(), WITHDRAWN)
        if self._strategy._mode.uses_tick_monitor:  # else it may be a bar until then
            ctx.exit_expected_until_ns = exit_until_ns
        self.wake(ctx)

    def _missing_since(self, ctx: PairContext, since_ns: int, reason: str) -> Unprotected:
        if ctx.unprotected is None:
            ctx.unprotected = Unprotected(since_ns, reason, counted_from_ns=since_ns)
            self._strategy.log.error(
                f"[{ctx.pair}] position_unprotected reason={reason}: no new position is "
                "opened until the venue holds the stop",
                color=LogColor.RED,
            )
        return ctx.unprotected

    # ---- looking again ---------------------------------------------------------------------

    def wake(self, ctx: PairContext) -> None:
        """Something changed, or a bar came: look soon whether a stop is missing."""
        s = self._strategy
        if s._shutdown_position_policy is not None:
            self.clear(ctx)
            return
        position = self._held(ctx) if self._stop_is_configured() else None
        if position is None or self._confirmed(ctx) >= Decimal(str(position.quantity)):
            self._protected(ctx)
        else:
            self._wake_in(ctx, _AFTER_EVENT_NS)

    def _protected(self, ctx: PairContext) -> None:
        state = ctx.unprotected
        self.clear(ctx)
        if state is not None and self._held(ctx) is not None:
            self._strategy.log.info(
                f"[{ctx.pair}] position_protected after {state.attempts} attempt(s)",
                color=LogColor.GREEN,
            )

    def clear(self, ctx: PairContext) -> None:
        ctx.unprotected = None
        self._cancel_timer(ctx)

    def _look(self, ctx: PairContext) -> None:
        s = self._strategy
        position = self._held(ctx)
        if position is None or s._shutdown_position_policy is not None:
            self.clear(ctx)
            return
        now_ns = s.clock.timestamp_ns()
        held = Decimal(str(position.quantity))
        if self._confirmed(ctx) >= held or self._is_dust(ctx, held):
            self._protected(ctx)
        elif (
            ctx.spot_release is not None
            or now_ns < ctx.exit_expected_until_ns
            or ctx.order_tracker.close_is_on_its_way(now_ns)
        ):
            self._wake_in(ctx, _SECOND_NS)  # it is being closed, or its stop put back
        elif self._close_if_overdue(ctx, position, now_ns):
            self._wake_in(ctx, _SECOND_NS)
        else:
            wait_ns = min(self._restore(ctx, position, now_ns), self._overdue_in(ctx, now_ns))
            self._wake_in(ctx, max(wait_ns, _AFTER_EVENT_NS))

    def _overdue_in(self, ctx: PairContext, now_ns: int) -> int:
        """How long until the position is closed for want of a stop."""
        state, after = ctx.unprotected, self._strategy.config.risk.trade.unprotected_close_after
        if state is None or after == 0 or state.closes >= _MOST_CLOSES:
            return RETRY_EVERY_NS
        due_ns = max(state.counted_from_ns + after * _SECOND_NS, state.next_close_ns)
        if not ctx.order_tracker.can_submit_close(now_ns):
            due_ns = max(due_ns, now_ns + _SECOND_NS)  # after a refused one
        return due_ns - now_ns

    def _close_if_overdue(self, ctx: PairContext, position: Position, now_ns: int) -> bool:
        """Close what no stop covers if that has lasted too long. Whether a close was sent."""
        s, state = self._strategy, ctx.unprotected
        if state is None or self._overdue_in(ctx, now_ns) > 0:
            return False
        missing = Decimal(str(position.quantity)) - self._confirmed(ctx)
        if state.close_quantity is not None and missing < state.close_quantity:
            state.closes = 0  # some of it went
        state.closes, state.close_quantity = state.closes + 1, missing
        state.next_close_ns = now_ns + _CLOSE_INFLIGHT_TIMEOUT_NS
        # What is left of an entry would open it again.
        s._signal_execution_coordinator._cancel_pending_entry_order(ctx)
        why = f"unprotected_too_long ({state.reason}, close {state.closes} of {_MOST_CLOSES})"
        if s._mode.uses_strategy_stops:
            sent = s._protective_stops.close_uncovered(ctx, missing, why)
        else:
            sent = self.close(ctx, position, missing, why)
        if state.closes == _MOST_CLOSES:
            s.log.error(
                f"[{ctx.pair}] unprotected_close_given_up: this was the last close sent for the "
                "missing stop. If the position is still there somebody has to look at it",
                color=LogColor.RED,
            )
        return sent

    def _restore(self, ctx: PairContext, position: Position, now_ns: int) -> int:
        """Place what is missing if it is time to. How long until the next look."""
        if self.missing(ctx, position) <= 0:
            # Something is on its way for all of it. An order the cache does not have is with
            # the runner's order gate.
            sent_ns = min(
                (
                    int(order.ts_last)
                    for order in map(self._strategy.cache.order, self._stop_ids(ctx))
                    if order is not None and not order.is_open
                ),
                default=ctx.stop_sent_ns,
            )
            waited_ns = now_ns - sent_ns
            if waited_ns < ANSWER_WAIT_NS:
                return ANSWER_WAIT_NS - waited_ns
            state = self._missing_since(ctx, sent_ns, UNANSWERED)
            state.reason, state.code = UNANSWERED, None
            return ANSWER_WAIT_NS
        settled_ns = int(position.ts_last) + ANSWER_WAIT_NS
        slots, first = self._strategy._mode.uses_strategy_stops, ctx.unprotected is None
        if slots and first and now_ns < settled_ns:
            return settled_ns - now_ns  # it covers what a fill added a moment after it
        state = self._missing_since(ctx, now_ns, WITHDRAWN)
        if slots and first:
            # Whoever closes the position by hand cancels its stops first.
            state.next_try_ns = now_ns + REPAIR_COOLDOWN_NS
        # A strategy that prices its stops has its own least time between two attempts.
        cool_down_ns = max(map(ctx.protective_slots.repair_deadline, (POSITION_SLOT, GUARD)))
        if now_ns >= max(state.next_try_ns, cool_down_ns):
            self._attempt(ctx, position, state, now_ns)
            return state.next_try_ns - now_ns
        return max(state.next_try_ns, cool_down_ns) - now_ns

    def _attempt(
        self, ctx: PairContext, position: Position, state: Unprotected, now_ns: int
    ) -> None:
        s = self._strategy
        state.next_try_ns = self._next_try_ns(state, now_ns)
        state.attempts += 1
        self._tried = False
        if s._mode.uses_strategy_stops:
            s._protective_stops.maintain(ctx)
        elif s._mode is SLTPMode.NATIVE_TRAILING:
            s._reconciler.ensure_native_trailing_exists(ctx, position)
        else:
            s._reconciler.ensure_exchange_sl_exists(ctx, position)
        if not self._tried and self.missing(ctx, position) > 0:
            state.reason, state.code = PRICE_UNAVAILABLE, None

    def _cancel_timer(self, ctx: PairContext) -> None:
        clock = self._strategy.clock
        if timer_name(ctx) in clock.timer_names():
            clock.cancel_timer(timer_name(ctx))

    def _wake_in(self, ctx: PairContext, wait_ns: int) -> None:
        s = self._strategy
        self._cancel_timer(ctx)

        def fire(_event: object) -> None:
            try:
                with s._checkpoint.event():
                    self._look(ctx)
            except Exception as exc:  # noqa: BLE001 — a timer callback must not stop the engine
                s.log.error(
                    f"[{ctx.pair}] unprotected_timer_failed error_type={type(exc).__name__}",
                    color=LogColor.RED,
                )
                self._wake_in(ctx, RETRY_EVERY_NS)

        s.clock.set_time_alert_ns(
            timer_name(ctx), s.clock.timestamp_ns() + wait_ns, callback=fire
        )

    # ---- when its price was passed ---------------------------------------------------------

    def missing(self, ctx: PairContext, position: Position) -> Decimal:
        """How much of the position no stop covers."""
        s = self._strategy
        if s._mode.uses_strategy_stops:
            return s._protective_stops.uncovered(ctx, position)
        covered = s._reconciler.covered_quantity(
            ctx, exchange_managed=s._mode is not SLTPMode.EXCHANGE
        )
        return max(Decimal(str(position.quantity)) - covered, Decimal(0))

    def stop_was_passed(self, ctx: PairContext, *, at_loss_bound: bool, reason: str) -> None:
        """The venue refused a stop, forgotten already, because the market is past it."""
        s = self._strategy
        if not s._mode.uses_exchange_sl:
            return
        trade = s.config.risk.trade
        why = ""
        if not trade.stop_loss.close_if_passed:
            why = "close_if_passed is off"
        elif at_loss_bound and not trade.max_loss_pct_written:
            why = "it stood at the default max_loss_pct, which nobody wrote down"
        if why:
            s.log.error(
                f"[{ctx.pair}] stop_passed_not_closed: the market is past the stop ({reason}) "
                f"and nothing is closed: {why}. The position has no stop there; somebody has to "
                "look at it",
                color=LogColor.RED,
            )
            return
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        if not positions:
            return
        missing = self.missing(ctx, positions[0])
        if missing > 0:
            self.close(ctx, positions[0], missing, f"stop_passed ({reason})")

    def close(self, ctx: PairContext, position: Position, quantity: Decimal, why: str) -> bool:
        """Close ``quantity`` of the position at the market. Whether a close was sent."""
        s = self._strategy
        now_ns = s.clock.timestamp_ns()
        if (
            s._shutdown_position_policy is not None  # the runner decides what becomes of it
            or not ctx.order_tracker.can_submit_close(now_ns)
        ):
            return False
        s.log.error(
            f"[{ctx.pair}] {why}: closing {quantity} of {position.quantity} at the market",
            color=LogColor.RED,
        )
        if quantity >= Decimal(str(position.quantity)):
            s._close_position_with_fallback(position)
        elif not self._close_part(ctx, position, quantity):
            return False
        ctx.order_tracker.mark_closing(now_ns, _CLOSE_INFLIGHT_TIMEOUT_NS)
        return True

    def _close_part(self, ctx: PairContext, position: Position, quantity: Decimal) -> bool:
        s = self._strategy
        instrument = s.cache.instrument(ctx.instrument_id)
        if instrument is None:
            s.log.error(f"Instrument not found: {ctx.instrument_id}")
            return False
        form = read_order_form(s.cache, ctx.instrument_id, s.log.warning)
        if form.submitted:
            sized = size_spot_exit(
                s.cache, ctx.instrument_id, quantity, ctx.spot_reserved_remainder, None
            )
            sized.announce(ctx.pair, warning=s.log.warning, info=s.log.info)
            if sized.refused:
                return False
            quantity = sized.quantity
        order = build_close_order(s.order_factory, instrument, position, form, quantity)
        ctx.order_tracker.add_close_order(order.client_order_id)
        if cast("bool | None", s.submit_order(order)) is False:
            ctx.order_tracker.remove_order(order.client_order_id)
            return False
        return True
