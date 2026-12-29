"""Keeps the take-profit of an open position on the venue.

In exchange mode the take-profit is an order that rests beside the stop. It is placed when
the entry fills. Nothing placed it again when the venue refused it, when it was cancelled
from outside, or when a start found the position without it: the position then had its stop
and no way to take its profit. Every bar, and a start once, now looks at how much of the
position the resting take-profits cover, takes up those of this deployment that nobody
follows, and places what is missing.

It goes in at the price the position's last take-profit had. A start that found none has
none to go by and computes one from the average entry and the ATR as it is then, so an
ATR-based one can differ from what it was before the restart.

A take-profit protects nothing, so it gives way to everything that does:

- It is never placed while a close is under way or was refused: a venue may count what rests
  against what can still be reduced.
- It has a pace and a limit of its own. After five refusals in a row the position goes on
  without one, and that is said. A venue that is overloaded, and a refusal by the runner's
  order gate, count for nothing.

Two cases are left alone. A scaled take-profit is taken up at a start but not placed again:
what remains of a level cannot be told from the orders. And on a cash account the stop holds
all the coins, so a second sale beside it would only be refused.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

from custos_toolkit.risk.exchange_errors import classify_rejection_reason
from custos_toolkit.signals.types import Signal, SignalDirection
from nautilus_trader.common import LogColor
from nautilus_trader.model import OrderType

from custos_toolkit_nautilus.adapter.coordinators.trade_event_handler import protection_atr
from custos_toolkit_nautilus.adapter.entry_order_ids import EntryOrigin, entry_origin
from custos_toolkit_nautilus.adapter.pair_context import TakeProfitState
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode
from custos_toolkit_nautilus.adapter.strategy_core import read_cash_account

if TYPE_CHECKING:
    from custos_toolkit_nautilus.adapter.pair_context import PairContext
    from custos_toolkit_nautilus.adapter.runtime_types import Order, Position
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy

REPAIR_INTERVAL_NS = 60_000_000_000
MAX_REFUSALS = 5


class TakeProfitCoordinator:
    def __init__(self, strategy: NautilusTradingStrategy) -> None:
        self._strategy = strategy

    @staticmethod
    def _state(ctx: PairContext, position: Position) -> TakeProfitState:
        opened_ns = int(position.ts_opened)
        if ctx.take_profit.opened_ns != opened_ns:
            ctx.take_profit = TakeProfitState(opened_ns=opened_ns)
        return ctx.take_profit

    def placed(self, ctx: PairContext, position: Position, order: Order) -> None:
        """A single take-profit was sent for ``position``: its price is the one to go by."""
        self._state(ctx, position).price = Decimal(str(order.price))

    def refused(self, ctx: PairContext, reason: str) -> None:
        """The venue or the engine refused one."""
        state = ctx.take_profit
        if classify_rejection_reason(reason) == "server":
            return
        state.refusals += 1
        if state.refusals == MAX_REFUSALS:
            self._strategy.log.error(
                f"[{ctx.pair}] take_profit_given_up after {MAX_REFUSALS} refusals in a row "
                f"({reason}): the position keeps its stop and has no take-profit",
                color=LogColor.RED,
            )

    def maintain(self, ctx: PairContext) -> None:
        """Take up and place again what is missing, if anything is."""
        s = self._strategy
        if s._mode is not SLTPMode.EXCHANGE:
            return
        positions = s.cache.positions_open(instrument_id=ctx.instrument_id)
        if not positions:
            return
        position = positions[0]
        state = self._state(ctx, position)
        held = Decimal(str(position.quantity))
        missing = held - self._covered(ctx)
        if missing > 0 and self._claim(ctx, position, state):
            missing = held - self._covered(ctx)
        method = s.config.risk.trade.take_profit.method
        if method in ("none", "scaled") or read_cash_account(
            s.cache, ctx.instrument_id, s.log.warning
        ):
            return
        if missing <= 0:
            self._complete(ctx, state)
            return
        if not state.missing:
            state.missing = True
            s.log.warning(
                f"[{ctx.pair}] take_profit_missing for {missing} of {held}; the stop is not "
                "affected",
                color=LogColor.YELLOW,
            )
        now_ns = s.clock.timestamp_ns()
        tracker = ctx.order_tracker
        if (
            now_ns < state.next_try_ns
            or state.refusals >= MAX_REFUSALS
            or not tracker.can_submit_close(now_ns)
            or tracker.close_reject_count > 0
            or ctx.entry_after_close is not None
            or s._reconciler._holds_dust(ctx, position)
        ):
            return
        state.next_try_ns = now_ns + REPAIR_INTERVAL_NS
        direction = SignalDirection.ENTER_LONG if position.is_long else SignalDirection.ENTER_SHORT
        s._sltp_coordinator.submit_take_profit(
            ctx,
            Signal(direction=direction, price=Decimal(str(position.avg_px_open))),
            quantity=missing,
            atr=protection_atr(ctx),
            price=state.price,
        )

    def _covered(self, ctx: PairContext) -> Decimal:
        s = self._strategy
        for order_id in ctx.order_tracker.tp_order_ids:
            order = s.cache.order(order_id)
            if order is not None and order.is_closed:
                ctx.order_tracker.remove_order(order_id)
        return s._reconciler.open_quantity(ctx, ctx.order_tracker.tp_order_ids)

    def _claim(self, ctx: PairContext, position: Position, state: TakeProfitState) -> bool:
        """Follow the take-profits that rest and that nobody follows: a start begins with an
        empty tracker. One placed by hand, which its id shows, is left alone and counts for
        nothing."""
        s = self._strategy
        tracker = ctx.order_tracker
        found = [
            order
            for order in s._reconciler._find_protective_orders(ctx, position, OrderType.LIMIT)
            if order.client_order_id not in tracker.tp_order_ids
            and not order.is_pending_cancel
            and entry_origin(s.order_factory, order.client_order_id) is not EntryOrigin.FOREIGN
        ]
        for order in found:
            tracker.add_tp_order(order.client_order_id, order.leaves_qty)
            state.price = Decimal(str(order.price))
            s.log.info(
                f"[{ctx.pair}] Reclaimed take-profit {order.client_order_id} at {order.price}",
                color=LogColor.GREEN,
            )
        return bool(found)

    def _complete(self, ctx: PairContext, state: TakeProfitState) -> None:
        """All of the position is covered. What went wrong before is over once the venue
        holds every one of the orders, not while one is only on its way."""
        s = self._strategy
        orders = [s.cache.order(order_id) for order_id in ctx.order_tracker.tp_order_ids]
        if not all(order is not None and order.is_open for order in orders):
            return
        state.refusals = 0
        if state.missing:
            state.missing = False
            s.log.info(f"[{ctx.pair}] take_profit_restored", color=LogColor.GREEN)
