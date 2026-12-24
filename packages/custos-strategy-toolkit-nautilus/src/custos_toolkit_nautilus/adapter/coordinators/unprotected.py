"""What becomes of a position the venue takes no stop for.

A stop can be refused because the market is past its price already: the loss it was to end
is there. Placed again it is refused again, and the position runs on without one. What that
stop was for is then closed at the market, as the stop itself would have done.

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

from decimal import Decimal
from typing import TYPE_CHECKING, cast

from nautilus_trader.common import LogColor

from custos_toolkit_nautilus.adapter.orders import _CLOSE_INFLIGHT_TIMEOUT_NS
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode
from custos_toolkit_nautilus.adapter.spot_inventory import size_spot_exit
from custos_toolkit_nautilus.adapter.strategy_core import build_close_order, read_order_form

if TYPE_CHECKING:
    from custos_toolkit_nautilus.adapter.pair_context import PairContext
    from custos_toolkit_nautilus.adapter.runtime_types import Position
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy


class UnprotectedCoordinator:
    def __init__(self, strategy: NautilusTradingStrategy) -> None:
        self._strategy = strategy

    def missing(self, ctx: PairContext, position: Position) -> Decimal:
        """How much of the position no stop covers."""
        s = self._strategy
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
