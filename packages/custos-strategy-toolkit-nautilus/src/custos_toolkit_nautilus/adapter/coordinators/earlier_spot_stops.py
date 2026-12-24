"""Stops on a cash account that an earlier run of this strategy left.

The engine has no position for the coins a cash account held before a start, so a sell stop
that still covers them looks like one that covers nothing, and the sweep of stale orders would
cancel it (``OrderReconciler.sweep_stale_orders_for_pair``). It is cancelled only once the
account holds too little of the coin for any order to sell. Until then it stays, and that is
said once.

Nothing else of this strategy takes it down either: not an exit that needs coins, not
``emergency_close``, not the end of a run that cancels its orders. What those sell is the
position the engine shows, and the coins under such a stop are none of it. An emergency close
says how many it leaves. What the runner cancels by itself, it asks ``earlier_spot_stops()``
of the strategy first.

While one rests, this strategy buys nothing more of the coin. The engine does not know the
coins under the stop, so it would take their sale for a sale of the new ones: it would show no
position, and what was bought would lie there without a stop. Exits and stops go on.

One this run sent is judged as before: the engine has seen its position, so without one it
covers nothing, whatever else the account holds.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

from nautilus_trader.common import LogColor
from nautilus_trader.model import ClientOrderId, OrderSide

from custos_toolkit_nautilus.adapter.spot_inventory import (
    holds_sellable_coins,
    is_tradable,
    read_sellable,
)

if TYPE_CHECKING:
    from custos_toolkit_nautilus.adapter.pair_context import PairContext
    from custos_toolkit_nautilus.adapter.runtime_types import Order
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy


def _is_sell_stop(order: Order) -> bool:
    return order.side == OrderSide.SELL and "STOP" in order.order_type.name


class EarlierSpotStops:
    def __init__(self, strategy: NautilusTradingStrategy) -> None:
        self._strategy = strategy
        # The sell stops this run sent and that may still rest.
        self._sent: set[ClientOrderId] = set()
        self._said: set[ClientOrderId] = set()

    def sent(self, order: Order) -> None:
        """This run sent ``order``."""
        if not _is_sell_stop(order):
            return
        cache = self._strategy.cache
        self._sent = {
            oid
            for oid in self._sent
            if (known := cache.order(oid)) is not None and not known.is_closed
        }
        self._sent.add(order.client_order_id)

    def _is_left(self, ctx: PairContext, order: Order) -> bool:
        """Whether an earlier run left ``order``, or somebody placed it by hand, and it covers
        coins. One this run follows covers a position the engine shows."""
        return (
            _is_sell_stop(order)
            and order.client_order_id not in self._sent
            and order.client_order_id not in ctx.order_tracker.sl_order_ids
            and order.client_order_id not in ctx.order_tracker.exchange_sl_order_ids
            and holds_sellable_coins(self._strategy.cache, ctx.instrument_id, self._price(ctx))
        )

    def _price(self, ctx: PairContext) -> Decimal | None:
        bar = self._strategy.cache.bar(ctx.bar_type)
        return None if bar is None else Decimal(str(bar.close))

    def resting(self, ctx: PairContext) -> list[Order]:
        """Those that rest on this instrument and are not to be cancelled."""
        s = self._strategy
        return [
            order
            for order in s.cache.orders_open(instrument_id=ctx.instrument_id)
            if order.strategy_id == s.strategy_id and self._is_left(ctx, order)
        ]

    def holds_entry(self, ctx: PairContext) -> bool:
        """Whether such a stop keeps this strategy from buying the coin. Said each time."""
        resting = self.resting(ctx)
        if not resting:
            return False
        ids = ", ".join(str(order.client_order_id) for order in resting)
        self._strategy.log.warning(
            f"[{ctx.pair}] earlier_spot_stop_holds_entry {ids}: an earlier run left this stop, "
            "and the engine has no position for its coins. If it filled, coins bought now would "
            "be left without a stop, so nothing is bought. To enter again, cancel the stop at "
            "the exchange and sell or keep its coins by hand; no restart is needed",
            color=LogColor.YELLOW,
        )
        return True

    def cancel_resting_entry(self, ctx: PairContext) -> None:
        """An entry order an earlier run left beside such a stop could still fill: cancel it."""
        if ctx.order_tracker.entry_order_id is not None and self.resting(ctx):
            self._strategy._signal_execution_coordinator._cancel_pending_entry_order(ctx)

    def unsold(self) -> list[str]:
        """What an emergency close leaves, in words: the coins each cash account holds beside
        the position the engine shows."""
        s = self._strategy
        said = []
        for ctx in s._contexts.values():
            held = read_sellable(s.cache, ctx.instrument_id, None, total=True)
            if held is None:
                continue
            for position in s.cache.positions_open(instrument_id=ctx.instrument_id):
                if position.is_long:
                    held -= Decimal(str(position.quantity))
            if is_tradable(s.cache, ctx.instrument_id, held, self._price(ctx)):
                said.append(
                    f"[{ctx.pair}] emergency_close_leaves_coins quantity={held}: the engine has "
                    "no position for them, so none is sold, and "
                    f"{len(self.resting(ctx))} stop(s) of an earlier run stay. Sell by hand what "
                    "belongs to this strategy"
                )
        return said

    def stays(self, ctx: PairContext, order: Order) -> bool:
        """Whether ``order``, which the sweep would cancel, stays. Said when it does."""
        s = self._strategy
        if not self._is_left(ctx, order):
            return False
        if order.client_order_id not in self._said:
            self._said.add(order.client_order_id)
            s.log.warning(
                f"[{ctx.pair}] earlier_spot_stop_kept {order.client_order_id} "
                f"quantity={order.leaves_qty}: an earlier run left it, the engine shows no "
                "position, and the account still holds the coin. It stays until those are gone",
                color=LogColor.YELLOW,
            )
        return True
