"""
PairContext for multi-pair strategy support.

Encapsulates all state for a single trading pair within a multi-pair strategy.
"""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING

from custos_toolkit.position import PositionTracker
from nautilus_trader.model import BarType, ClientOrderId, InstrumentId

from custos_toolkit_nautilus.adapter.orders import OrderTracker
from custos_toolkit_nautilus.adapter.protective_slots import ProtectiveSlots
from custos_toolkit_nautilus.adapter.tick_monitor import TickMonitorManager

if TYPE_CHECKING:
    from custos_toolkit_nautilus.adapter.coordinators.signal_execution import EntryAfterClose
    from custos_toolkit_nautilus.adapter.coordinators.spot_release import SpotRelease
    from custos_toolkit_nautilus.adapter.execution import ExecutionManager
    from custos_toolkit_nautilus.adapter.filter_manager import FilterManager
    from custos_toolkit_nautilus.adapter.orders import (
        NativeTrailingStopSubmitter,
        StopLossSubmitter,
        TakeProfitSubmitter,
    )


@dataclass
class TakeProfitState:
    """What is known about the take-profit of one position."""

    # The position it is about: a netting position opened again keeps its id, not this.
    opened_ns: int | None = None
    price: Decimal | None = None
    refusals: int = 0
    next_try_ns: int = 0
    missing: bool = False


@dataclass
class Unprotected:
    """Since when and why a position has less of a stop at the venue than it needs."""

    since_ns: int
    reason: str
    code: str | None = None
    attempts: int = 0
    next_try_ns: int = 0
    # From when the time after which the position is closed counts: since it is without, or
    # since the runner's order gate last let nothing through.
    counted_from_ns: int = 0
    # The closes sent for that, with nothing gone since the first, and for how much.
    closes: int = 0
    close_quantity: Decimal | None = None
    next_close_ns: int = 0


@dataclass(frozen=True)
class LastStop:
    """The price of the stop that was sent or taken up last, for the position it guards."""

    opened_ns: int
    price: Decimal
    at_loss_bound: bool = False


@dataclass
class PairContext:
    """
    Encapsulates all state for a single trading pair.

    Each trading pair in a multi-pair strategy gets its own PairContext,
    which holds the instrument identifiers, state trackers, indicators,
    and execution components.

    Attributes:
        pair: Trading pair identifier (e.g., "BTC-USDT")
        instrument_id: NautilusTrader instrument ID
        bar_type: Bar type for this pair
        position_tracker: Tracks position state
        order_tracker: Tracks order IDs for SL/TP
        tick_monitor: Optional tick-level monitoring
        execution_manager: Manages order creation and execution
        sl_submitter: Creates stop loss orders
        tp_submitter: Creates take profit orders
        indicators: Strategy-managed indicators for this pair
        warmed_up: Whether indicators are warmed up
    """

    pair: str
    instrument_id: InstrumentId
    bar_type: BarType

    # State managers (created with defaults)
    position_tracker: PositionTracker = field(default_factory=PositionTracker)
    order_tracker: OrderTracker = field(default_factory=OrderTracker)
    tick_monitor: TickMonitorManager | None = None
    # Strategy-priced stops, per slot of the position (strategy SL/TP mode only)
    protective_slots: ProtectiveSlots = field(default_factory=ProtectiveSlots)

    # Execution components (initialized by strategy)
    execution_manager: "ExecutionManager | None" = None
    sl_submitter: "StopLossSubmitter | None" = None
    tp_submitter: "TakeProfitSubmitter | None" = None
    # Exchange-managed trailing stop submitter (native_trailing mode only)
    native_trailing_submitter: "NativeTrailingStopSubmitter | None" = None

    # Filter manager for per-pair filters (initialized by strategy)
    filter_manager: "FilterManager | None" = None

    # Indicator references (managed by concrete strategy)
    indicators: dict[str, object] = field(default_factory=dict)

    # Position size factor (dynamic, set by per-pair filters, reset after each use)
    size_reduction_factor: float = 1.0

    # Entry delay window (ns); set when filters fail with on_filter_fail="delay",
    # keeps blocking entries until bar.ts_event passes it (0 = no delay)
    filter_delay_until: int = 0

    # Capital allocated for current position (for correct release on close)
    allocated_capital: Decimal = field(default_factory=lambda: Decimal("0"))

    # The sub-step part of the base balance a cash account held when the strategy
    # started: no exit of this run sells it. None when there was no cash account to
    # read, and then nothing is reserved.
    spot_reserved_remainder: Decimal | None = None

    # State flags
    warmed_up: bool = False
    break_even_applied: bool = False
    # The price reached the break-even trigger while the runner would have refused the new
    # stop: the move is still owed, also if the price has come back below the trigger.
    break_even_due: bool = False
    # An entry on the other side that waits for the open position to be closed.
    entry_after_close: "EntryAfterClose | None" = None
    # Own stops being taken down so that a cash account can sell the coins they hold.
    spot_release: "SpotRelease | None" = None

    # Entry signal id of the current position (set on entry), used to link subsequent
    # SL/TP orders back to that signal -- both as an order tag and in
    # strategy._order_signal_map. See adapter/signal_correlation.py.
    active_signal_id: str | None = None

    # Entry orders found resting at the start that this strategy cannot follow: the tracker
    # holds one. No entry goes out while one of them can still fill.
    unowned_entry_order_ids: set[ClientOrderId] = field(default_factory=set)
    # Orders this strategy does not follow whose fill added to its position, until the
    # runner has taken them for its alert.
    unfollowed_fills: list[tuple[ClientOrderId, InstrumentId]] = field(default_factory=list)

    # Stale-order sweep rate guard: client_order_id -> last cancel attempt (ns)
    stale_cancel_attempts: dict[object, int] = field(default_factory=dict)

    # When it was last said that this instrument has more than one position.
    several_positions_said_ns: int | None = None

    # Set while a stop is missing (``coordinators.unprotected``).
    unprotected: Unprotected | None = None
    # When a stop was last sent.
    stop_sent_ns: int = 0
    # A tick exit has taken the stops down and closes on a coming tick: until then none is
    # placed again.
    exit_expected_until_ns: int = 0
    # What a lost stop of the position held now is placed again at (exchange mode).
    last_stop: LastStop | None = None
    # What is known about the take-profit of the position held now (exchange mode).
    take_profit: TakeProfitState = field(default_factory=TakeProfitState)

    # native_trailing protection rebuild cooldown (ns).
    # Guards the per-bar self-heal against a reject->rebuild->reject flood when the
    # venue keeps rejecting the trailing stop. 0 = may rebuild now.
    native_trailing_rebuild_deadline_ns: int = 0
    # Same rate guard for standard/hybrid exchange stop coverage repair.
    exchange_sl_rebuild_deadline_ns: int = 0

    def reset(self) -> None:
        """Reset context state to initial values."""
        self.position_tracker = PositionTracker()
        self.order_tracker = OrderTracker()
        self.protective_slots = ProtectiveSlots()
        self.indicators.clear()
        self.warmed_up = False
        self.break_even_applied = False
        self.break_even_due = False
        self.entry_after_close = None
        self.spot_release = None
        self.active_signal_id = None
        self.allocated_capital = Decimal("0")
        self.stale_cancel_attempts.clear()
        self.unprotected = None
        self.stop_sent_ns = 0
        self.exit_expected_until_ns = 0
        self.last_stop = None
        self.take_profit = TakeProfitState()
        self.native_trailing_rebuild_deadline_ns = 0
        self.exchange_sl_rebuild_deadline_ns = 0
        if self.tick_monitor:
            self.tick_monitor.reset()
