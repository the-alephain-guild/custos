"""Keeping a preserved position's exchange stops up while a shutdown lasts.

After ``prepare_shutdown("preserve")``, or once a runner gave up its flatten
(``shutdown_incomplete``), the strategy decides nothing, and the stops at the venue are all
that protects a position. A runner waits for them before it says the strategy stopped; this
is what puts back what is missing meanwhile, in every mode that rests a stop on the venue.

A repair is one pass over one instrument: the mode's own self-heal, which places what the
stops at the venue do not cover. Three things start one: a bar, the runner's poll
(``repair_protection``), and a timer of the instrument's own. Each instrument keeps two
times.

- **When the next repair may submit.** Set ten seconds ahead before any protective order of
  the instrument is submitted while the shutdown preserves it, sent or refused at once, so a
  repair started from inside that submission already finds it ahead. One repair may submit
  one order per missing stop; what one repair submits is one attempt, however the clock
  moves between its orders. A stop the venue refuses does not bring it nearer. Attempts
  refused here, before anything left, back off: ten seconds three times, then 20, 40, 80,
  160 and 300, and 300 after that, until an order leaves, the venue accepts a protective
  order, the stops cover the position again, or the runner gives up a flatten. An order
  that leaves brings the time back to ten seconds after it, also where an earlier order of
  the same repair was refused; a venue that accepts one brings it back to ten seconds after
  the last attempt. The instrument's next look moves with it. Only ``False`` from ``submit_order`` is seen of a refusal,
  not its reason, so a refusal for another reason does not shorten the wait.
- **When the instrument is looked at next.** After every repair, whatever it did, while the
  stops the venue accepted do not cover the position (the runner's own test), a timer of the
  instrument's name is set for the later of that time and ten seconds from now. A timer
  already set is left as it is. One that fires runs a repair, which sets the next.

Once the stops cover the position no timer is set. An order or position event of the
instrument (a protective order done or modified, a fill) sets one a second ahead, or at
the time the next repair may submit if that is later; it submits nothing itself. While the
shutdown lasts a slot stop's or a guard's cooldown in ``sl_tp_mode: strategy`` is no later
than when the next repair may submit, and the rebuild interval of the other modes is not
waited for.

Nothing is repaired while the runner flattens, and nothing after the strategy stopped.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import TYPE_CHECKING

from nautilus_trader.common import LogColor
from nautilus_trader.model import InstrumentId, OrderSide

from custos_toolkit_nautilus.adapter.spot_inventory import read_dust

if TYPE_CHECKING:
    from custos_toolkit_nautilus.adapter.pair_context import PairContext
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy

_SECOND_NS = 1_000_000_000
# Between two repairs of one instrument that submit, and before the next look at it.
REPAIR_INTERVAL_NS = 10 * _SECOND_NS
# How soon an order or position event has the instrument looked at.
EVENT_WAKE_NS = 1 * _SECOND_NS
# After the n-th refusal in a row before anything left, the next repair waits this long.
LOCAL_REFUSAL_BACKOFF_NS: tuple[int, ...] = tuple(
    seconds * _SECOND_NS for seconds in (10, 10, 10, 20, 40, 80, 160, 300)
)


def backoff_after(refusals: int) -> int:
    """How long the next repair waits after ``refusals`` local refusals in a row."""
    index = min(max(refusals, 1), len(LOCAL_REFUSAL_BACKOFF_NS)) - 1
    return LOCAL_REFUSAL_BACKOFF_NS[index]


def timer_name(instrument_id: InstrumentId) -> str:
    return f"shutdown-repair-{instrument_id}"


def is_dust(strategy: NautilusTradingStrategy, ctx: PairContext, quantity: Decimal) -> bool:
    """Whether a holding of ``quantity`` on ``ctx``'s instrument is too small for any order
    to sell, priced at the newest bar: the toolkit places no stop for it, here or in its
    self-heal."""
    cache = strategy.cache
    latest = cache.bar(ctx.bar_type)
    price = None if latest is None else Decimal(str(latest.close))
    return read_dust(cache, ctx.instrument_id, quantity, price, lambda _message: None) is not None


def stops_cover_position(strategy: NautilusTradingStrategy, ctx: PairContext) -> bool:
    """Whether stops the venue accepted would close all of ``ctx``'s position.

    The runner's test: an order counts if it is a stop of any kind on the closing side, the
    venue has accepted it, its cancel and any modification are answered, its quantity is in
    the base currency, and it only reduces or is the position's own strategy's. What is
    still open of a partly filled stop counts. No position, or one too small to be sold,
    needs nothing; more than one open position for the instrument is not judged covered."""
    cache = strategy.cache
    positions = [
        position
        for position in cache.positions_open(instrument_id=ctx.instrument_id)
        if not position.is_closed and not strategy._spot_shorts.is_false(position)
    ]
    if not positions:
        return True
    if len(positions) > 1:
        return False
    position = positions[0]
    quantity = Decimal(str(position.quantity))
    if is_dust(strategy, ctx, quantity):
        return True
    closing = OrderSide.SELL if position.is_long else OrderSide.BUY
    covered = Decimal("0")
    for order in cache.orders_open(instrument_id=ctx.instrument_id):
        if "STOP" not in order.order_type.name or order.side != closing:
            continue
        if order.is_pending_cancel or order.is_pending_update or order.is_quote_quantity:
            continue
        if not (order.is_reduce_only or order.strategy_id == position.strategy_id):
            continue
        covered += Decimal(str(order.leaves_qty))
    return covered >= quantity


class ShutdownRepair:
    """The two times of each instrument and the repairs they pace. Dependencies are reached
    through the strategy."""

    def __init__(self, strategy: NautilusTradingStrategy) -> None:
        self._strategy = strategy
        self._next_submit_ns: dict[str, int] = {}
        self._refusals: dict[str, int] = {}
        # Per instrument: the attempt a repair under way submits in, the last attempt that
        # had a refusal counted or an order leave, and when the last submission was. An
        # attempt is one repair, or one submission outside a repair.
        self._attempts = 0
        self._open_attempt: dict[str, int] = {}
        self._last_attempt: dict[str, int] = {}
        self._last_attempt_ns: dict[str, int] = {}
        self._repairing: set[str] = set()
        # The timers this has set and not seen fire or cancelled.
        self._armed: set[str] = set()
        self._stopped = False

    # ---- state ------------------------------------------------------------------------

    @property
    def preserving(self) -> bool:
        """Whether a shutdown preserves the positions now: declared ``preserve``, or a
        flatten the runner gave up."""
        return self._strategy._shutdown_position_policy == "preserve"

    def next_submit_ns(self, instrument_id: InstrumentId) -> int:
        """When the next repair of ``instrument_id`` may submit; 0 when it may now."""
        return self._next_submit_ns.get(str(instrument_id), 0)

    def local_refusals(self, instrument_id: InstrumentId) -> int:
        """Protective orders of ``instrument_id`` refused in a row before anything left."""
        return self._refusals.get(str(instrument_id), 0)

    def cooldown_until(self, instrument_id: InstrumentId, deadline_ns: int) -> int:
        """A slot stop's or guard's cooldown as it is to be written: while a shutdown lasts,
        no later than when the next repair of the instrument may submit."""
        if self._strategy._shutdown_position_policy is None:
            return deadline_ns
        return min(deadline_ns, self.next_submit_ns(instrument_id))

    def clear(self) -> None:
        """A start or reset: nothing is carried over from the last run."""
        self._cancel_timers(set(self._armed))
        self._next_submit_ns.clear()
        self._refusals.clear()
        self._open_attempt.clear()
        self._last_attempt.clear()
        self._last_attempt_ns.clear()
        self._repairing.clear()
        self._stopped = False

    def stop(self) -> None:
        """The strategy stopped: no timer stays and none is set again. A repair asked for
        after this (the runner giving up a flatten) still runs once."""
        self._stopped = True
        self._cancel_timers(set(self._armed))

    def restart(self, ctx: PairContext) -> None:
        """The runner gave up its flatten after cancelling the stops: what the times say
        no longer fits what rests, so they start over and the next repair runs at once."""
        key = str(ctx.instrument_id)
        self._next_submit_ns.pop(key, None)
        self._refusals.pop(key, None)
        self._last_attempt.pop(key, None)
        self._cancel_timers({timer_name(ctx.instrument_id)})

    def _cancel_timers(self, names: set[str]) -> None:
        names &= self._armed
        if not names:
            return
        clock = self._strategy.clock
        live = set(clock.timer_names())
        for name in names:
            self._armed.discard(name)
            if name in live:
                clock.cancel_timer(name)

    # ---- submissions --------------------------------------------------------------------

    def before_submit(self, instrument_id: InstrumentId) -> None:
        """A protective order of ``instrument_id`` is submitted next."""
        if not self.preserving:
            return
        key = str(instrument_id)
        now_ns = self._strategy.clock.timestamp_ns()
        self._next_submit_ns[key] = max(
            self._next_submit_ns.get(key, 0), now_ns + REPAIR_INTERVAL_NS
        )

    def after_submit(self, instrument_id: InstrumentId, *, refused: bool) -> None:
        """What became of it: ``refused`` before anything left, or sent. The orders one
        repair submits are one attempt, however far the clock moves between them, and a
        submission outside a repair is an attempt of its own; one order of an attempt that
        left makes it a sent one."""
        if not self.preserving:
            return
        key = str(instrument_id)
        now_ns = self._strategy.clock.timestamp_ns()
        attempt = self._open_attempt.get(key)
        if attempt is None:
            self._attempts += 1
            attempt = self._attempts
        self._last_attempt_ns[key] = now_ns
        counted = self._last_attempt.get(key) == attempt
        self._last_attempt[key] = attempt
        if not refused:
            # An order left: the back-off starts again at ten seconds from this one, also
            # where an earlier order of the same attempt was refused and pushed it out.
            self._refusals.pop(key, None)
            self._bring_back(instrument_id, now_ns + REPAIR_INTERVAL_NS, look_again=False)
            return
        if counted:
            return
        refusals = self._refusals.get(key, 0) + 1
        self._refusals[key] = refusals
        self._next_submit_ns[key] = max(
            self._next_submit_ns.get(key, 0), now_ns + backoff_after(refusals)
        )
        if refusals > 3:
            self._strategy.log.warning(
                f"shutdown_protection_refused_locally instrument={instrument_id} "
                f"refusals={refusals} next_in_s={backoff_after(refusals) // _SECOND_NS}",
                color=LogColor.YELLOW,
            )

    def venue_accepted(self, instrument_id: InstrumentId) -> None:
        """The venue accepted a protective order of ``instrument_id``: the refusals end, and
        what they had pushed out goes back to ten seconds after the last attempt, the time
        the next repair may submit and the instrument's next look alike. What else of the
        position is uncovered is then repaired at that pace again, not after the longest
        wait the refusals had built up."""
        key = str(instrument_id)
        self._refusals.pop(key, None)
        if not self.preserving:
            return
        s = self._strategy
        last_ns = self._last_attempt_ns.get(key, s.clock.timestamp_ns())
        self._bring_back(instrument_id, last_ns + REPAIR_INTERVAL_NS, look_again=True)

    def _bring_back(self, instrument_id: InstrumentId, bound: int, *, look_again: bool) -> None:
        """No wait the refusals of ``instrument_id`` had built up lasts past ``bound``: the
        time the next repair may submit, and the instrument's next look with it. Its timer
        is set again where that time moved, or wherever ``look_again``."""
        key = str(instrument_id)
        later = self._next_submit_ns.get(key, 0) > bound
        if later:
            self._next_submit_ns[key] = bound
        if not (later or look_again):
            return
        s = self._strategy
        name = timer_name(instrument_id)
        if name not in self._armed:
            return
        self._cancel_timers({name})
        ctx = s._contexts.get(instrument_id)
        if ctx is not None:
            self._schedule(ctx, EVENT_WAKE_NS)

    # ---- repairs ------------------------------------------------------------------------

    def repair(
        self,
        ctx: PairContext,
        *,
        on_bar: bool = False,
        heal: Callable[[PairContext], None] | None = None,
        what: str = "repairing protection during a shutdown",
    ) -> None:
        """One repair of ``ctx``'s instrument, if the shutdown preserves it and its time to
        submit has come; then its next look is set. One already under way for the
        instrument, a repair started from inside its own submission, does nothing.

        ``heal`` replaces the mode's self-heal and runs whatever the stops cover. A failure
        is logged: the next repair tries again."""
        s = self._strategy
        if not self.preserving or not s.rests_exchange_protection():
            return
        key = str(ctx.instrument_id)
        if key in self._repairing:
            return
        with s._checkpoint.event():
            try:
                if heal is None and stops_cover_position(s, ctx):
                    self._refusals.pop(key, None)
                    if on_bar and s._mode.uses_strategy_stops:
                        # Housekeeping as on any bar: nothing is missing to place.
                        s._protective_stops.maintain(ctx)
                    return
                if heal is not None or s.clock.timestamp_ns() >= self.next_submit_ns(
                    ctx.instrument_id
                ):
                    self._repairing.add(key)
                    self._attempts += 1
                    self._open_attempt[key] = self._attempts
                    try:
                        with s._checkpoint.judged(what):
                            (heal or self._heal)(ctx)
                    finally:
                        self._open_attempt.pop(key, None)
                        self._repairing.discard(key)
            except Exception as exc:  # noqa: BLE001 — one instrument's failure must not stop the others
                # The type only: the text of an exception may carry what is not to be logged.
                s.log.error(
                    f"[{ctx.pair}] shutdown_protection_repair_failed "
                    f"error_type={type(exc).__name__}; the next repair tries again",
                    color=LogColor.RED,
                )
            self._schedule(ctx, REPAIR_INTERVAL_NS)

    def wake(self, ctx: PairContext) -> None:
        """An order or position event of ``ctx``'s instrument: have it looked at soon."""
        s = self._strategy
        if self._stopped or not self.preserving or not s.rests_exchange_protection():
            return
        self._schedule(ctx, EVENT_WAKE_NS)

    def _heal(self, ctx: PairContext) -> None:
        s = self._strategy
        mode = s._mode
        if mode.uses_strategy_stops:
            slots = ctx.protective_slots
            bound = self.next_submit_ns(ctx.instrument_id)
            for name, deadline in list(slots.repair_deadlines.items()):
                slots.repair_deadlines[name] = min(deadline, bound)
            s._protective_stops.maintain(ctx)
        elif mode.uses_native_trailing:
            s._reconciler.ensure_native_trailing_protection(ctx, in_shutdown=True)
        elif mode.uses_exchange_sl:
            s._reconciler.ensure_exchange_sl_protection(ctx, in_shutdown=True)

    def _schedule(self, ctx: PairContext, delay_ns: int) -> None:
        """Set ``ctx``'s instrument's timer unless its stops cover the position or one is
        set already."""
        s = self._strategy
        if self._stopped or not self.preserving:
            return
        key = str(ctx.instrument_id)
        try:
            covered = stops_cover_position(s, ctx)
        except Exception as exc:  # noqa: BLE001 — what cannot be read is not covered
            s.log.warning(
                f"[{ctx.pair}] shutdown_protection_unreadable "
                f"error_type={type(exc).__name__}; looked at again later",
                color=LogColor.YELLOW,
            )
            covered = False
        if covered:
            self._refusals.pop(key, None)
            return
        clock = s.clock
        name = timer_name(ctx.instrument_id)
        if name in clock.timer_names():
            return
        at_ns = max(self.next_submit_ns(ctx.instrument_id), clock.timestamp_ns() + delay_ns)
        instrument_id = ctx.instrument_id

        def fire(_event: object) -> None:
            # Gone first, so the repair below may set it again.
            self._armed.discard(name)
            if name in clock.timer_names():
                clock.cancel_timer(name)
            current = s._contexts.get(instrument_id)
            if current is None or self._stopped:
                return
            try:
                self.repair(current)
            except Exception as exc:  # noqa: BLE001 — a timer callback must not stop the engine
                s.log.error(
                    f"[{current.pair}] shutdown_protection_timer_failed "
                    f"error_type={type(exc).__name__}",
                    color=LogColor.RED,
                )

        clock.set_time_alert_ns(name, at_ns, callback=fire)
        self._armed.add(name)
