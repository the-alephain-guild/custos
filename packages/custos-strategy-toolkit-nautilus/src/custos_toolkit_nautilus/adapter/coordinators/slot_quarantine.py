"""A quarantined instrument's slot stops: what still happens to them, and how it ends.

An instrument is quarantined when its slot state can no longer be vouched for
(``coordinators.checkpoint_keeper``, ``adapter.protective_judgement``). Its slots then
decide nothing: no stop is placed, moved or cancelled for them, and what the venue holds
stays. Two things go on.

What the position has that nothing covers gets one more stop, a guard. It is looked for
when the quarantine begins, with every fill and on every bar: the position less the open
quantity of the stops that count (``coverage``), so a guard on its way counts too. A
guard the venue refuses is tried again after a cooldown; one refused for triggering at
once leaves at the market instead. Its price is that of the tightest position-wide stop
left. With none left it is the one the checkpoint has for this position, unless the bound
of the position's average is tighter; a price the market has passed by then takes the
quantity out at the market. While the runner flattens before a stop nothing is
guarded: the position is being closed, and a stop would be in the way. If the runner gives
that up, what is still held is guarded again at once.

The quarantine ends when the venue reports the position closed. What still rests of the
strategy's slot orders is cancelled, and once the last one is done new risk is allowed
again. An order of anybody else's that only reduces, a stop placed by hand say, keeps it as
it would at a start: it is named and left alone, and every bar looks again. A position
the instrument has by then (a fill through zero, an entry that was still resting) keeps it
quarantined: the closed position's stops cannot act on it, and it is guarded like any
other. There is no way out that keeps the position.
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal
from typing import TYPE_CHECKING

from nautilus_trader.common import LogColor
from nautilus_trader.model import ClientOrderId, OrderType

from custos_toolkit_nautilus.adapter.protective_judgement import (
    GuardOrder,
    HeldPosition,
    RestingOrder,
    coverage,
    guard_for,
    orders_considered,
    own_slot_orders,
    recorded_stop,
)
from custos_toolkit_nautilus.adapter.protective_order_ids import owner_token
from custos_toolkit_nautilus.adapter.protective_slots import POSITION_SLOT
from custos_toolkit_nautilus.adapter.strategy_core import order_only_reduces, read_cash_account

if TYPE_CHECKING:
    from nautilus_trader.model import OrderFilled

    from custos_toolkit_nautilus.adapter.coordinators.protective_stops import (
        ProtectiveStopCoordinator,
    )
    from custos_toolkit_nautilus.adapter.pair_context import PairContext
    from custos_toolkit_nautilus.adapter.runtime_types import Order, Position
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy

# What a refused guard's cooldown is kept under; no slot can have this name.
GUARD = "@guard"
# Between two attempts to restore a slot's missing coverage or to guard a position, so a
# venue that keeps refusing a stop is not asked again on every bar.
REPAIR_COOLDOWN_NS = 30_000_000_000


def held_position(position: Position) -> HeldPosition:
    """``position`` as the venue reports it, in decimals."""
    average = position.avg_px_open
    return HeldPosition(
        is_long=position.is_long,
        quantity=Decimal(str(position.quantity)),
        average=Decimal(str(average)) if average else Decimal("0"),
    )


def _resting(order: Order, *, cash_account: bool | None, strategy_id: object) -> RestingOrder:
    trigger = order.trigger_price if order.order_type == OrderType.STOP_MARKET else None
    return RestingOrder(
        order_id=str(order.client_order_id),
        side=order.side.name,
        order_type=order.order_type.name,
        trigger_price=None if trigger is None else Decimal(str(trigger)),
        quantity=Decimal(str(order.quantity)),
        leaves=Decimal(str(order.leaves_qty)),
        reduces=order_only_reduces(order, cash_account=cash_account, strategy_id=strategy_id),
        cancel_pending=order.is_pending_cancel,
    )


def resting_orders(
    strategy: NautilusTradingStrategy, ctx: PairContext, named: Iterable[str] = ()
) -> list[RestingOrder]:
    """Every order of ``ctx``'s instrument the venue may still act on: open, on its way
    there or held by the emulator, and any of ``named`` that is not done. On a cash account
    the strategy's own sells only reduce, whatever flag they carry."""
    cache = strategy.cache
    # Asked on every bar and every fill: an account that cannot be read is said elsewhere.
    cash_account = read_cash_account(cache, ctx.instrument_id, lambda _message: None)
    found: dict[str, Order] = {
        str(order.client_order_id): order
        for group in (cache.orders_open, cache.orders_inflight, cache.orders_emulated)
        for order in group(instrument_id=ctx.instrument_id)
    }
    for key in named:
        if key not in found:
            order = cache.order(ClientOrderId(key))
            if order is not None and order.instrument_id == ctx.instrument_id:
                found[key] = order
    return [
        _resting(order, cash_account=cash_account, strategy_id=strategy.strategy_id)
        for order in found.values()
        if not order.is_closed
    ]


class SlotQuarantine:
    """What goes on for a quarantined instrument. Dependencies are reached through the
    strategy and the slot-stop coordinator that owns this."""

    def __init__(self, strategy: NautilusTradingStrategy, stops: ProtectiveStopCoordinator) -> None:
        self._strategy = strategy
        self._stops = stops
        # The orders last said to keep a quarantine from ending, by instrument.
        self._in_the_way: dict[str, frozenset[str]] = {}

    # ---- what is not covered ----------------------------------------------------------

    def guard(self, ctx: PairContext, *, at_market: bool = False) -> None:
        """Place a guard for what no stop of the open position covers, if anything.

        ``at_market``: the venue said a stop there would trigger at once, so what is
        missing leaves now."""
        s = self._strategy
        slots = ctx.protective_slots
        if self._stops.open_position(ctx) is None:
            return
        if not at_market and s.clock.timestamp_ns() < slots.repair_deadline(GUARD):
            return
        if self._stops._tick_size(ctx) is None:
            s.log.error(
                f"[{ctx.pair}] The quarantined position cannot be guarded: its instrument "
                "is not in the cache",
                color=LogColor.RED,
            )
            return
        needed = self._needed(ctx)
        if needed is None:
            return
        s.log.error(
            f"[{ctx.pair}] {needed.quantity} of the quarantined position is not covered; "
            f"guarding it at {needed.price} ({needed.source.value})",
            color=LogColor.RED,
        )
        self._stops._send(
            ctx, POSITION_SLOT, needed.quantity, needed.price, at_market=at_market, guard=True
        )

    def uncovered(self, ctx: PairContext, *, confirmed: bool = False) -> Decimal:
        """How much of the open position nothing covers, a guard on its way counted unless
        only what the venue has ``confirmed`` is asked for."""
        needed = self._needed(ctx, confirmed=confirmed)
        return Decimal("0") if needed is None else needed.quantity

    def _needed(self, ctx: PairContext, *, confirmed: bool = False) -> GuardOrder | None:
        s = self._strategy
        slots = ctx.protective_slots
        position, tick_size = self._stops.open_position(ctx), self._stops._tick_size(ctx)
        if position is None or tick_size is None:
            return None
        held = held_position(position)
        section = s._checkpoint.quarantined_section(ctx)
        guards = {str(order_id) for order_id in slots.guard_ids()}
        named = [r.order_id for r in (*section.orders, *section.intents, *section.guards)]
        resting = resting_orders(s, ctx, [*named, *sorted(guards)])
        known = {order.order_id for order in resting}
        # A guard the cache does not have yet is on its way for all that was asked, as it was
        # sent: the position may have turned over since.
        resting += [
            RestingOrder(
                order_id=str(order_id),
                side=guard.side,
                order_type=guard.order_type,
                trigger_price=None,
                quantity=guard.quantity,
                leaves=guard.quantity,
                reduces=True,
            )
            for order_id, guard in slots.guards_sent().items()
            if str(order_id) not in known and s.cache.order(order_id) is None
        ]
        if confirmed:
            orders = ((each, s.cache.order(ClientOrderId(each.order_id))) for each in resting)
            resting = [each for each, order in orders if order is not None and order.is_open]
        covered = coverage(
            resting,
            section,
            held,
            guards=guards,
            leaving={
                *(str(order_id) for order_id in slots.superseded),
                *(str(order_id) for order_id in slots.retired_ids()),
            },
        )
        return guard_for(
            held,
            covered,
            recorded=recorded_stop(section, held),
            max_loss_pct=Decimal(str(s.config.risk.trade.max_loss_pct)),
            tick_size=tick_size,
        )

    # ---- what the venue reports ---------------------------------------------------------

    def on_fill(self, ctx: PairContext, event: OrderFilled) -> None:
        """A fill, whosever: the position it left is guarded."""
        order = self._strategy.cache.order(event.client_order_id)
        if order is None or order.is_closed:
            ctx.protective_slots.detach_order(event.client_order_id)
        self.guard(ctx)
        self._release_when_done(ctx)

    def on_accepted(self, ctx: PairContext, client_order_id: ClientOrderId) -> None:
        slots = ctx.protective_slots
        if slots.is_guard(client_order_id):
            slots.repair_deadlines.pop(GUARD, None)

    def on_canceled(self, ctx: PairContext, client_order_id: ClientOrderId) -> None:
        """An order is gone. A position it covered is looked at on the next bar, not now:
        whoever closes the position by hand cancels its stops first."""
        ctx.protective_slots.detach_order(client_order_id)
        self._release_when_done(ctx)

    def on_refused(
        self, ctx: PairContext, client_order_id: ClientOrderId, *, reason: str, at_once: bool
    ) -> bool:
        """Settle a refused slot order or guard. Returns whether it was one."""
        s = self._strategy
        slots = ctx.protective_slots
        if slots.is_done(client_order_id):
            return True
        if client_order_id not in slots.tracked_order_ids():
            return False
        order = s.cache.order(client_order_id)
        was_stop = order is None or order.order_type == OrderType.STOP_MARKET
        slots.detach_order(client_order_id)
        slots.repair_deadlines[GUARD] = s._shutdown_repair.cooldown_until(
            ctx.instrument_id, s.clock.timestamp_ns() + REPAIR_COOLDOWN_NS
        )
        s.log.error(
            f"[{ctx.pair}] Order {client_order_id} of the quarantined position was refused "
            f"({reason})",
            color=LogColor.RED,
        )
        s._unprotected.refused(ctx, reason)
        if at_once and was_stop:
            self.guard(ctx, at_market=True)
        self._release_when_done(ctx)
        return True

    def on_position_closed(self, ctx: PairContext) -> int:
        """The venue closed the position: cancel what is left of its slot orders, and end
        the quarantine once they are gone. Returns how many cancels were sent."""
        s = self._strategy
        if s.cache.positions_open(instrument_id=ctx.instrument_id):
            return 0
        slots = ctx.protective_slots
        left = self._own_orders(ctx)
        for order_id in left:
            slots.hold_retired(order_id)
        self._cancel(ctx, left)
        slots.clear()
        s._checkpoint.begin_release(ctx)
        self._release_when_done(ctx)
        return len(left)

    # ---- per bar --------------------------------------------------------------------------

    def maintain(self, ctx: PairContext) -> None:
        """Forget what is done, push the cancels of a closed position along, or guard the
        one that is open."""
        s = self._strategy
        slots = ctx.protective_slots
        for order_id in slots.tracked_order_ids():
            order = s.cache.order(order_id)
            if order is None or order.is_closed:
                slots.detach_order(order_id)
        if s._checkpoint.releasing(ctx):
            if not s.cache.positions_open(instrument_id=ctx.instrument_id):
                self._cancel(ctx, self._own_orders(ctx), again=True)
                self._release_when_done(ctx)
                return
            s._checkpoint.end_release(ctx)
        self.guard(ctx)

    # ---- the end ---------------------------------------------------------------------------

    def _own_orders(self, ctx: PairContext) -> list[ClientOrderId]:
        """The strategy's slot orders the venue is not done with, told by their ids: a
        restart may have found some that no slot knows."""
        s = self._strategy
        tracked = [str(order_id) for order_id in ctx.protective_slots.tracked_order_ids()]
        resting = resting_orders(s, ctx, tracked)
        own = {r.order_id for r in own_slot_orders(resting, owner_token(str(s.strategy_id)))}
        own |= {order.order_id for order in resting} & set(tracked)
        return [ClientOrderId(key) for key in sorted(own)]

    def _cancel(
        self, ctx: PairContext, order_ids: list[ClientOrderId], *, again: bool = False
    ) -> None:
        with self._strategy._checkpoint.cancels_exempt(ctx.instrument_id, order_ids):
            for order_id in order_ids:
                if again:
                    self._stops._chase(ctx, order_id)
                else:
                    self._stops._cancel(ctx, order_id)

    def _release_when_done(self, ctx: PairContext) -> None:
        """End the quarantine of a position the venue closed, once nothing is left that a
        start would hold it for: any order that only reduces, whosever. One that is not the
        strategy's own slot order is not cancelled; it would act on the next position."""
        s = self._strategy
        keeper = s._checkpoint
        if not keeper.releasing(ctx) or s.cache.positions_open(instrument_id=ctx.instrument_id):
            return
        own = {str(order_id) for order_id in self._own_orders(ctx)}
        section = keeper.quarantined_section(ctx)
        named = [r.order_id for r in (*section.orders, *section.intents, *section.guards)]
        left = frozenset(orders_considered(resting_orders(s, ctx, named), section, None))
        others, key = left - own, str(ctx.instrument_id)
        if others and others != self._in_the_way.get(key):
            s.log.warning(
                f"[{ctx.pair}] The position is closed, and protective orders that are not this "
                f"strategy's to cancel still rest ({', '.join(sorted(others))}): the quarantine "
                "stays until they are gone",
                color=LogColor.YELLOW,
            )
        self._in_the_way[key] = others
        if not own and not others:
            keeper.release(ctx, "the venue closed the position and no protective order is left")
