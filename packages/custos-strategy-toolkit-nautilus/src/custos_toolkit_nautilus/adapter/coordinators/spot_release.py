"""Selling coins that the strategy's own stops hold.

A cash account's resting stop is a plain sale: the venue sets its coins aside, and nothing
else can sell them. So an exit, a partial exit, a reversal's close and the runner's
containment have to take the stop down first. That is done here, per instrument, in steps:

1. **withdrawing**: the own protective orders are cancelled, and the prices of the stops
   among them remembered. While one of them has no answer nothing is sold.
2. **selling**: once every one is gone and the account shows their coins free, or five
   seconds after the last of them went, the exit that asked is run again.
3. **restoring**: once the sale is over, what is left of the position gets its stops back at
   the prices they had, not at newly computed ones: a stop moved to break-even stays there.
   If the market has gone through such a price meanwhile, what is left is sold instead.

A cancel the venue refuses ends it at step 1: nothing is sold and what was cancelled is put
back. So does a shutdown that preserves the position. One that flattens it cancels and sells
by itself, and what is under way here is dropped.

While this runs the position is without a venue stop for the time a cancel and a market order
take, and nothing else of the strategy places one: it would take the coins back. No entry on
the instrument goes out either.

An event never takes a step itself, it only brings the next look near. NautilusTrader calls
``on_order_canceled`` before ``on_order_event``, and it is there that a runner's order gate
learns the stop is gone: a sale sent from the first would be judged while the gate still
counts the stop's coins as sold, and refused. A timer also covers what comes without an event
(the balance), and every bar looks again.

Nothing of this is kept over a restart. A start repairs a missing stop as after any other
crash, at a price computed anew.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

from nautilus_trader.common import LogColor
from nautilus_trader.model import ClientOrderId, OrderSide, PriceType

from custos_toolkit_nautilus.adapter.coordinators.shutdown_repair import is_dust
from custos_toolkit_nautilus.adapter.spot_inventory import read_sellable
from custos_toolkit_nautilus.adapter.strategy_core import read_cash_account

if TYPE_CHECKING:
    from custos_toolkit_nautilus.adapter.pair_context import PairContext
    from custos_toolkit_nautilus.adapter.runtime_types import Order
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy

_SECOND_NS = 1_000_000_000
# How long the account may take to show the coins of a cancelled stop as free.
BALANCE_WAIT_NS = 5 * _SECOND_NS
# After an event, for everybody else who hears of it to have heard.
_AFTER_EVENT_NS = _SECOND_NS // 1000
_BALANCE_POLL_NS = _SECOND_NS // 5
# How long an order may go unanswered before it is looked at without an event.
_ANSWER_WAIT_NS = 5 * _SECOND_NS

Phase = Literal["withdrawing", "selling", "restoring"]


@dataclass(frozen=True)
class _Stop:
    """A stop that was taken down: what it takes to put it back."""

    price: Decimal
    quantity: Decimal
    exchange_managed: bool


@dataclass
class SpotRelease:
    """One release under way."""

    # Sends the exit that asked; None once nothing is to be sold any more.
    sell: Callable[[], object] | None
    wanted: Decimal
    # Told when the exit that asked is given up unsent.
    abandon: Callable[[], None]
    since_ns: int
    phase: Phase = "withdrawing"
    stops: list[_Stop] = field(default_factory=list)
    withdrawn: list[ClientOrderId] = field(default_factory=list)
    refused: set[ClientOrderId] = field(default_factory=set)
    sales: set[ClientOrderId] = field(default_factory=set)
    # What the account should show free once the withdrawn orders are gone.
    expected: Decimal = Decimal("0")
    # Since when the present step waits for the balance; 0 while it does not.
    waiting_ns: int = 0
    # Within a step: what it causes comes back here as events, and must not start another.
    busy: bool = False
    resold: bool = False
    # The stops are only moved, to the average entry.
    breaks_even: bool = False


def _nothing() -> None: ...


def _is_stop(order: Order) -> bool:
    return "STOP" in order.order_type.name


def timer_name(ctx: PairContext) -> str:
    return f"spot-release-{ctx.instrument_id}"


class SpotReleaseCoordinator:
    """The releases of each instrument. Dependencies are reached through the strategy."""

    def __init__(self, strategy: NautilusTradingStrategy) -> None:
        self._strategy = strategy

    # ---- asked by the exits --------------------------------------------------------------

    def begin(
        self,
        ctx: PairContext,
        wanted: Decimal,
        sell: Callable[[], object],
        abandon: Callable[[], None] = _nothing,
    ) -> bool:
        """Whether an exit of ``wanted`` has to wait for the stops to come down: then they
        are being taken down, and ``sell`` is called when they are. False where it can go
        now, also where nothing of the strategy's own is in its way."""
        s = self._strategy
        active = ctx.spot_release
        if active is not None:
            if active.busy and active.phase == "selling":
                return False
            if active.phase == "withdrawing" and active.sell is not None and wanted > active.wanted:
                # The larger exit covers the smaller one that began this.
                active.abandon()
                active.sell, active.wanted, active.abandon = sell, wanted, abandon
            else:
                abandon()
            return True
        resting = self._in_the_way_of(ctx, wanted)
        if not resting:
            return False
        release = SpotRelease(sell, wanted, abandon, s.clock.timestamp_ns())
        free = self._sellable(ctx) or Decimal("0")
        release.expected = min(
            wanted, free + sum((Decimal(str(o.leaves_qty)) for o in resting), Decimal("0"))
        )
        exchange_managed = set(ctx.order_tracker.exchange_sl_order_ids)
        for order in resting:
            release.withdrawn.append(order.client_order_id)
            if _is_stop(order):
                release.stops.append(
                    _Stop(
                        Decimal(str(order.trigger_price)),
                        Decimal(str(order.leaves_qty)),
                        order.client_order_id in exchange_managed,
                    )
                )
        s.log.info(
            f"[{ctx.pair}] An exit of {wanted} waits for {len(resting)} own order(s) that hold "
            f"the coins (free={free})",
            color=LogColor.YELLOW,
        )
        self._withdraw(ctx, release, resting)
        return True

    def move_stop(self, ctx: PairContext, price: Decimal, quantity: Decimal) -> bool:
        """Whether a new stop for ``quantity`` at ``price`` has to wait for the old ones to
        come down: then they are, and it is placed once they have. False where the coins are
        free, or no cash account holds them."""
        s = self._strategy
        if ctx.spot_release is not None:
            return True
        resting = self._in_the_way_of(ctx, quantity)
        if not resting:
            return False
        release = SpotRelease(None, Decimal("0"), _nothing, s.clock.timestamp_ns())
        release.breaks_even = True
        release.withdrawn = [order.client_order_id for order in resting]
        release.stops = [_Stop(price, quantity, bool(ctx.order_tracker.exchange_sl_order_ids))]
        self._withdraw(ctx, release, resting)
        return True

    def _in_the_way_of(self, ctx: PairContext, wanted: Decimal) -> list[Order]:
        """The own resting orders without which ``wanted`` could be sold, if that is so."""
        s = self._strategy
        if read_cash_account(s.cache, ctx.instrument_id, s.log.warning) is not True:
            return []
        free = self._sellable(ctx)
        return [] if free is None or free >= wanted else self._own_protection(ctx)

    def _withdraw(self, ctx: PairContext, release: SpotRelease, resting: list[Order]) -> None:
        s = self._strategy
        ctx.spot_release = release
        release.busy = True
        try:
            for order in resting:
                if not order.is_pending_cancel:
                    s.cancel_order(order)
        finally:
            release.busy = False
        self.advance(ctx)

    # ---- told by the events ----------------------------------------------------------------

    def cancel_refused(self, ctx: PairContext, order_id: ClientOrderId) -> None:
        release = ctx.spot_release
        if release is not None and order_id in release.withdrawn:
            release.refused.add(order_id)
            self.advance(ctx)

    def shutdown_declared(self, policy: str) -> None:
        """Preserve: nothing more is sold, and the stops go back. Flatten: the runner cancels
        and closes by itself."""
        for ctx in self._strategy._contexts.values():
            release = ctx.spot_release
            if release is None:
                continue
            if policy == "flatten":
                self._end(ctx)
            elif release.phase == "withdrawing":
                release.sell = None
                self.advance(ctx)

    def clear(self) -> None:
        """The run is over."""
        for ctx in self._strategy._contexts.values():
            if ctx.spot_release is not None:
                ctx.entry_after_close = None
                self._end(ctx)

    def advance(self, ctx: PairContext) -> None:
        """Something happened that the next step may wait for: take it as soon as the event
        has been told to everybody."""
        release = ctx.spot_release
        if release is None or release.busy:
            return
        if not self._strategy.cache.positions_open(instrument_id=ctx.instrument_id):
            self._end(ctx)
        else:
            self._wake_in(ctx, _AFTER_EVENT_NS)

    def _take_a_step(self, ctx: PairContext) -> None:
        """Take the next step if what it waits for is there."""
        release = ctx.spot_release
        if release is None:
            return
        if not self._strategy.cache.positions_open(instrument_id=ctx.instrument_id):
            self._end(ctx)
            return
        release.busy = True
        try:
            wait_ns = self._step(ctx, release)
        finally:
            release.busy = False
        if wait_ns is None:
            self._end(ctx)
        elif ctx.spot_release is release:
            self._wake_in(ctx, wait_ns)

    # ---- the steps -------------------------------------------------------------------------

    def _step(self, ctx: PairContext, release: SpotRelease) -> int | None:
        """One step. How long until it is looked at again without an event; None when the
        release is over."""
        s = self._strategy
        if release.phase == "withdrawing":
            left = [o for o in map(s.cache.order, release.withdrawn) if o and not o.is_closed]
            stale = s.clock.timestamp_ns() - release.since_ns >= _ANSWER_WAIT_NS
            unanswered = [
                o
                for o in left
                if o.client_order_id not in release.refused and (o.is_pending_cancel or not stale)
            ]
            if unanswered:
                return _ANSWER_WAIT_NS
            if left:
                s.log.error(
                    f"[{ctx.pair}] {len(left)} own order(s) that hold the coins could not be "
                    "cancelled; nothing is sold and the others are put back",
                    color=LogColor.RED,
                )
                release.sell = None
            if release.sell is not None:
                if self._balance_is_due(ctx, release, release.expected):
                    return _BALANCE_POLL_NS
                release.phase = "selling"
                self._sell(ctx, release)
        if release.phase == "selling":
            if any(self._may_still_trade(release, order_id) for order_id in release.sales):
                return _ANSWER_WAIT_NS
        if release.phase != "restoring":
            release.phase, release.waiting_ns = "restoring", 0
        return self._restore(ctx, release)

    def _sell(self, ctx: PairContext, release: SpotRelease) -> None:
        sell, release.sell = release.sell, None
        if sell is None:
            return
        before = self._closing_ids(ctx)
        release.since_ns, release.waiting_ns = self._strategy.clock.timestamp_ns(), 0
        sell()
        release.sales = self._closing_ids(ctx) - before
        if release.sales:
            release.abandon = _nothing

    def _may_still_trade(self, release: SpotRelease, order_id: ClientOrderId) -> bool:
        order = self._strategy.cache.order(order_id)
        if order is not None:
            return not order.is_closed
        # A runner's order gate may hold the order; one that never comes was not sent.
        return self._strategy.clock.timestamp_ns() - release.since_ns < _ANSWER_WAIT_NS

    def _restore(self, ctx: PairContext, release: SpotRelease) -> int | None:
        s = self._strategy
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        if not positions or not release.stops:
            return None
        held = Decimal(str(positions[0].quantity))
        resting = sum(
            (
                Decimal(str(o.leaves_qty))
                for o in self._own_protection(ctx)
                if _is_stop(o) and not o.is_pending_cancel
            ),
            Decimal("0"),
        )
        missing = held - resting
        if missing <= 0 or is_dust(s, ctx, held):
            return None
        stops = sorted(release.stops, key=lambda stop: stop.price, reverse=True)
        price = self._latest_price(ctx)
        if (
            price is not None
            and price <= stops[0].price
            and not release.resold
            and s._shutdown_position_policy != "preserve"
        ):
            if self._balance_is_due(ctx, release, missing):
                return _BALANCE_POLL_NS
            s.log.warning(
                f"[{ctx.pair}] The market went through the stop at {stops[0].price} while it was "
                f"down (last={price}); selling what is left",
                color=LogColor.YELLOW,
            )
            release.resold, release.phase = True, "selling"
            release.sell = lambda: s._close_position_with_fallback(positions[0])
            self._sell(ctx, release)
            return self._step(ctx, release)
        if self._balance_is_due(ctx, release, missing):
            return _BALANCE_POLL_NS
        sellable = self._sellable(ctx)
        left = missing if sellable is None else min(missing, sellable)
        for stop in stops:
            # The last one takes what an entry added since.
            quantity = left if stop is stops[-1] else min(left, stop.quantity)
            if quantity <= 0:
                break
            left -= quantity
            placed = s._sltp_coordinator.put_back_stop(
                ctx, stop.price, quantity, exchange_managed=stop.exchange_managed
            )
            ctx.break_even_applied |= release.breaks_even and placed
        return None

    # ---- what the account and the cache say --------------------------------------------------

    def _balance_is_due(self, ctx: PairContext, release: SpotRelease, amount: Decimal) -> bool:
        """Whether to wait for the account to show ``amount`` free. What it holds in all is
        the most there can be: a fee taken in the coin leaves less than the position."""
        sellable = self._sellable(ctx)
        if sellable is None or sellable >= min(amount, self._sellable(ctx, total=True) or amount):
            return False
        now_ns = self._strategy.clock.timestamp_ns()
        release.waiting_ns = release.waiting_ns or now_ns
        return now_ns - release.waiting_ns < BALANCE_WAIT_NS

    def _sellable(self, ctx: PairContext, *, total: bool = False) -> Decimal | None:
        return read_sellable(
            self._strategy.cache, ctx.instrument_id, ctx.spot_reserved_remainder, total=total
        )

    def _own_protection(self, ctx: PairContext) -> list[Order]:
        """This strategy's resting sales that are no close or partial exit under way, and no
        stop an earlier run left: that one holds coins which are not the position's."""
        closes = set(ctx.order_tracker.close_order_ids)
        closes.update(o.client_order_id for o in self._strategy._earlier_spot_stops.resting(ctx))
        return [
            order
            for order in self._strategy.cache.orders_open(instrument_id=ctx.instrument_id)
            if order.side == OrderSide.SELL
            and order.strategy_id == self._strategy.strategy_id
            and order.client_order_id not in closes
        ]

    @staticmethod
    def _closing_ids(ctx: PairContext) -> set[ClientOrderId]:
        return {*ctx.order_tracker.close_order_ids, *ctx.order_tracker.tp_order_ids}

    def _latest_price(self, ctx: PairContext) -> Decimal | None:
        """The last price seen: a trade, else the middle of the book, else the bar's close."""
        cache = self._strategy.cache
        for kind in (PriceType.LAST, PriceType.MID):
            price = cache.price(ctx.instrument_id, kind)
            if price is not None:
                return Decimal(str(price))
        latest = cache.bar(ctx.bar_type)
        return None if latest is None else Decimal(str(latest.close))

    # ---- the end and the timer ---------------------------------------------------------------

    def _end(self, ctx: PairContext) -> None:
        release, ctx.spot_release = ctx.spot_release, None
        if release is None:
            return
        self._cancel_timer(ctx)
        release.abandon()
        self._strategy._signal_execution_coordinator.enter_after_close(ctx)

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
                    self._take_a_step(ctx)
            except Exception as exc:  # noqa: BLE001 — a timer callback must not stop the engine
                s.log.error(
                    f"[{ctx.pair}] spot_release_timer_failed error_type={type(exc).__name__}",
                    color=LogColor.RED,
                )

        s.clock.set_time_alert_ns(
            timer_name(ctx), s.clock.timestamp_ns() + wait_ns, callback=fire
        )
