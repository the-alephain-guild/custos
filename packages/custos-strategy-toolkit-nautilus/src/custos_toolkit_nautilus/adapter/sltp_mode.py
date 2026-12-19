"""SL/TP execution mode taxonomy with per-mode behavior.

Consolidates the previously scattered ``sl_tp_mode`` string dispatch (~22 call
sites across the strategy base class, OrderReconciler, and ConfigSummaryLogger)
into a single typed enum. Capability properties replace the boolean guard
branches; ``on_entry_filled`` is the single colocated dispatch for the post-fill
protection differences between modes.

The string values match ``SL_TP_MODES`` in ``custos_toolkit_nautilus.adapter.config.risk`` so a
mode can be built straight from config: ``SLTPMode(config.risk.trade.sl_tp_mode)``.
"""

from __future__ import annotations

from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING

from custos_toolkit.signals.types import SignalDirection

if TYPE_CHECKING:
    from custos_toolkit.signals.types import Signal
    from nautilus_trader.model import Price, Quantity

    from custos_toolkit_nautilus.adapter.pair_context import PairContext
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy

    from .runtime_types import Position


class SLTPMode(str, Enum):  # noqa: UP042 - preserve pre-T4b str(Enum) runtime semantics
    """How stop-loss / take-profit protection is placed and managed.

    - ``EXCHANGE``: SL and TP both submitted as resting exchange orders.
    - ``TICK``: protection handled by tick-level monitoring (no exchange SL).
    - ``HYBRID``: safety SL on the exchange, TP / trailing via tick monitoring.
    - ``NATIVE_TRAILING``: a single exchange-managed trailing stop is the
      protective order; no independent tick SL, take-profit, or break-even.
    - ``STRATEGY``: the strategy prices its own exchange stops, one covering the
      whole position and optional ones for parts of it; no take-profit, trailing,
      break-even or tick exits.
    """

    EXCHANGE = "exchange"
    TICK = "tick"
    HYBRID = "hybrid"
    NATIVE_TRAILING = "native_trailing"
    STRATEGY = "strategy"

    @property
    def uses_native_trailing(self) -> bool:
        """Whether this mode places an exchange-managed trailing stop."""
        return self is SLTPMode.NATIVE_TRAILING

    @property
    def uses_tick_monitor(self) -> bool:
        """Whether this mode builds and feeds a tick monitor (init + process)."""
        return self in (SLTPMode.TICK, SLTPMode.HYBRID)

    @property
    def subscribes_tick_stream(self) -> bool:
        """Whether tick stream subscription is worthwhile.

        native_trailing exits are venue-managed (tick handlers early-return), so
        subscribing the tick stream would only waste bandwidth.
        """
        return self not in (SLTPMode.NATIVE_TRAILING, SLTPMode.STRATEGY)

    @property
    def allows_break_even(self) -> bool:
        """Whether break-even stop adjustment applies.

        native_trailing's trailing stop is itself a dynamic stop; a separate
        break-even stop_market would be untracked and conflict with it. In strategy
        mode the strategy alone moves its stops.
        """
        return self not in (SLTPMode.NATIVE_TRAILING, SLTPMode.STRATEGY)

    @property
    def uses_strategy_stops(self) -> bool:
        """Whether the strategy prices its own protective stops through slots."""
        return self is SLTPMode.STRATEGY

    @property
    def uses_exchange_sl(self) -> bool:
        """Whether this mode keeps a resting exchange stop-loss order."""
        return self in (SLTPMode.EXCHANGE, SLTPMode.HYBRID)

    def on_entry_filled(
        self,
        strategy: NautilusTradingStrategy,
        ctx: PairContext,
        signal: Signal,
        position: Position | None,
        entry_px: Decimal | Price | float,
        entry_atr: Decimal | float | None,
        *,
        protection_quantity: Quantity | Decimal | None = None,
        initialize_position: bool = True,
    ) -> None:
        """Submit post-fill protection for an entry, per this mode.

        ``entry_px`` is the raw fill price; it is converted to ``Decimal`` only on
        the tick/hybrid path that seeds the tick monitor, matching the original
        lazy-conversion behavior (exchange/native_trailing never touch it).
        """
        # Passed straight through rather than spread from a dict: every submitter
        # reads None as "use the position quantity", and a **kwargs spread widens to
        # any keyword the submitter takes, including ones this quantity is not.
        if self is SLTPMode.EXCHANGE:
            strategy._sltp_coordinator.submit_stop_loss(ctx, signal, quantity=protection_quantity)
            strategy._sltp_coordinator.submit_take_profit(ctx, signal, quantity=protection_quantity)
        elif self is SLTPMode.TICK:
            if initialize_position:
                _init_tick_position(ctx, signal, position, entry_px, entry_atr)
            else:
                _extend_tick_base(ctx, protection_quantity)
        elif self is SLTPMode.HYBRID:
            strategy._sltp_coordinator.submit_safety_stop_loss(
                ctx, signal, quantity=protection_quantity
            )
            if initialize_position:
                _init_tick_position(ctx, signal, position, entry_px, entry_atr)
            else:
                _extend_tick_base(ctx, protection_quantity)
        elif self is SLTPMode.NATIVE_TRAILING:
            strategy._sltp_coordinator.submit_native_trailing(
                ctx, signal, quantity=protection_quantity
            )
        elif self is SLTPMode.STRATEGY:
            strategy._protective_stops.on_entry_filled(
                ctx, signal, position, entry_px, protection_quantity
            )


def _extend_tick_base(ctx: PairContext, additional: Quantity | Decimal | None) -> None:
    """A later lot of the same entry enlarges what the scaled exits are shares of."""
    if ctx.tick_monitor is None or additional is None:
        return
    ctx.tick_monitor.extend_base(Decimal(str(additional)))


def _init_tick_position(
    ctx: PairContext,
    signal: Signal,
    position: Position | None,
    entry_px: Decimal | Price | float,
    entry_atr: Decimal | float | None,
) -> None:
    """Seed the tick monitor with the just-opened position (tick/hybrid)."""
    if position is None or ctx.tick_monitor is None:
        return
    is_long = signal.direction == SignalDirection.ENTER_LONG
    ctx.tick_monitor.init_position(
        entry_price=Decimal(str(entry_px)),
        is_long=is_long,
        entry_atr=entry_atr,
        # Scaled exits are shares of the position the monitor starts on, matching what
        # exchange mode prices its resting levels against.
        quantity=Decimal(str(position.quantity)),
    )
