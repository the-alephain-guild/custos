"""Stops on a cash account that an earlier run of this strategy left.

The engine has no position for the coins a cash account held before a start, so a sell stop
that still covers them looks like one that covers nothing, and the sweep of stale orders would
cancel it (``OrderReconciler.sweep_stale_orders_for_pair``). It is cancelled only once the
account holds too little of the coin for any order to sell. Until then it stays, and that is
said once.

One this run sent is judged as before: the engine has seen its position, so without one it
covers nothing, whatever else the account holds.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

from nautilus_trader.common import LogColor
from nautilus_trader.model import ClientOrderId, OrderSide

from custos_toolkit_nautilus.adapter.spot_inventory import holds_sellable_coins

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

    def stays(self, ctx: PairContext, order: Order) -> bool:
        """Whether ``order``, which no position of the engine needs, still covers coins.

        For an order the sweep would cancel, with no position open."""
        s = self._strategy
        if not _is_sell_stop(order) or order.client_order_id in self._sent:
            return False
        bar = s.cache.bar(ctx.bar_type)
        price = None if bar is None else Decimal(str(bar.close))
        if not holds_sellable_coins(s.cache, ctx.instrument_id, price):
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
