"""
NautilusTrader base strategy with common trading, risk, and position logic.

Provides an abstract base strategy class (ABC) that implements common functionality
shared by all strategies:
- Signal filtering (volatility, ADX, volume, time, cooldown)
- Risk controls (daily loss limits, drawdown, consecutive losses)
- Position management (sizing, scaling, limits)
- Stop loss management (fixed, ATR, indicator, trailing)
- Take profit management (fixed, ATR, risk_reward, scaled exits)

Strategies extend NautilusTradingStrategy and MUST implement abstract methods:
- on_strategy_start(): Initialize strategy-specific indicators
- on_strategy_stop(): Cleanup resources
- on_reset(): Reset strategy state
- calculate_signal(ctx, bar): Return Signal object for trading decision
- get_indicator_history(): Return indicator data for visualization

Optional hooks (have default implementations):
- on_pre_bar(ctx, bar): Pre-bar custom filtering before standard filters
- on_post_bar(ctx, bar): Post-bar processing after position management
- calculate_position_size(ctx, signal): Custom position sizing logic

Per-bar subclass hooks receive ctx: PairContext (carrying .pair / .instrument_id).
Build Signal with ctx.pair (Signal is a platform-neutral DTO and, per mandatory-rules
rule 5, may only carry the pair string).
"""

import inspect
import os
from abc import abstractmethod
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path as _Path
from typing import Any

import msgspec
from custos_toolkit.position import PositionSizer
from custos_toolkit.risk import (
    DrawdownStop,
    OrderPriceCalculator,
    RiskController,
    RiskManager,
)
from custos_toolkit.signals.types import Signal, SignalDirection
from custos_toolkit.warmup import WarmupConfig
from custos_toolkit.warmup.exceptions import CheckpointValidationError
from nautilus_trader.common import LogColor
from nautilus_trader.model import (
    Bar,
    BarType,
    ClientId,
    ClientOrderId,
    InstrumentId,
    OmsType,
    OrderAccepted,
    OrderCanceled,
    OrderCancelRejected,
    OrderDenied,
    OrderExpired,
    OrderFilled,
    OrderUpdated,
    OrderRejected,
    OrderSide,
    PositionClosed,
    Price,
    Quantity,
    QuoteTick,
    TradeTick,
)

from custos_toolkit_nautilus.adapter.cancel_audit import (
    record_cancel_confirmed,
    record_cancel_refused,
)
from custos_toolkit_nautilus.adapter.capital_allocator import CapitalAllocator
from custos_toolkit_nautilus.adapter.config import TickMonitoringConfig
from custos_toolkit_nautilus.adapter.coordinators import (
    CheckpointKeeper,
    ConfigSummaryLogger,
    EarlierSpotStops,
    EquityProvider,
    ExecutionCoordinator,
    FilterCoordinator,
    OrderReconciler,
    PairContextCoordinator,
    ProtectiveStopCoordinator,
    RiskControlCoordinator,
    SignalExecutionCoordinator,
    SizingCoordinator,
    SLTPCoordinator,
    TakeProfitCoordinator,
    UnprotectedCoordinator,
    SnapshotCoordinator,
    StartupValidator,
    TradeEventHandler,
    WarmupCoordinator,
)
from custos_toolkit_nautilus.adapter.coordinators.entry_reservation import unowned_entry_orders
from custos_toolkit_nautilus.adapter.coordinators.risk_control import PeakResetPreview
from custos_toolkit_nautilus.adapter.coordinators.shutdown_repair import ShutdownRepair, is_dust
from custos_toolkit_nautilus.adapter.coordinators.spot_release import SpotReleaseCoordinator
from custos_toolkit_nautilus.adapter.coordinators.spot_shorts import FalseSpotShort, SpotShorts
from custos_toolkit_nautilus.adapter.coordinators.trade_event_handler import observe_lifecycle
from custos_toolkit_nautilus.adapter.coordinators.unprotected import UnprotectedPosition
from custos_toolkit_nautilus.adapter.filter_manager import FilterManager
from custos_toolkit_nautilus.adapter.orders import (
    NATIVE_TRAILING_MAX_PCT,
    NATIVE_TRAILING_MIN_PCT,
    OrderTracker,
)
from custos_toolkit_nautilus.adapter.pair_context import PairContext
from custos_toolkit_nautilus.adapter.protective_checkpoint import (
    RECONCILIATION_CONFIRMING_VENUES,
    check_directory,
)
from custos_toolkit_nautilus.adapter.protective_replacement import (
    RunDeclaration,
    RunEnvironment,
    VenueCapabilityNotRegistered,
    VenueKey,
    reduce_only_close_measured,
)
from custos_toolkit_nautilus.adapter.protective_slots import POSITION_SLOT, StopDecision
from custos_toolkit_nautilus.adapter.runtime_types import Order, Position
from custos_toolkit_nautilus.adapter.signal_correlation import (
    generate_signal_id,
)
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode
from custos_toolkit_nautilus.adapter.strategy_core import (
    NautilusStrategyCore,
    order_only_reduces,
    read_cash_account,
)
from custos_toolkit_nautilus.adapter.trading_config import NautilusTradingStrategyConfig
from custos_toolkit_nautilus.adapter.utils import (
    deep_asdict,
    derive_bar_type,
)
from custos_toolkit_nautilus.adapter.warmup_manager import WarmupManager


def _reached_by_cancel_of_all(
    cache: Any, instrument_id: InstrumentId, order_side: OrderSide | None, strategy_id: Any
) -> dict[Any, Any]:
    """The orders NautilusTrader's own cancel of all reaches, by id: those of
    ``strategy_id``, or everybody's when it is None."""
    side = OrderSide.NO_ORDER_SIDE if order_side is None else order_side
    reached: dict[Any, Any] = {}
    for found in (
        cache.orders_open(instrument_id=instrument_id, strategy_id=strategy_id),
        cache.orders_inflight(instrument_id=instrument_id, strategy_id=strategy_id),
        cache.orders_emulated(instrument_id=instrument_id, strategy_id=strategy_id),
    ):
        for order in found:
            if side == OrderSide.NO_ORDER_SIDE or order.side == side:
                reached.setdefault(order.client_order_id, order)
    return reached


def _after_fill(strategy: "NautilusTradingStrategy", instrument_id: InstrumentId) -> None:
    """A fill: the lifecycle is brought up to date, and while a shutdown preserves the
    position it is looked at again soon. NautilusTrader updates the position before it
    publishes the fill, so the cache already holds what the fill left."""
    ctx = strategy._get_context_from_instrument(instrument_id)
    if ctx is None:
        return
    observe_lifecycle(strategy, ctx)
    strategy._spot_release.advance(ctx)
    strategy._shutdown_repair.wake(ctx)
    strategy._unprotected.wake(ctx)


def _enter_after_close(strategy: "NautilusTradingStrategy", instrument_id: InstrumentId) -> None:
    """An order has ended without filling: it may be the close an entry waited for."""
    ctx = strategy._get_context_from_instrument(instrument_id)
    if ctx is not None:
        strategy._spot_release.advance(ctx)
        strategy._signal_execution_coordinator.enter_after_close(ctx)


def _wake_repair(strategy: "NautilusTradingStrategy", instrument_id: InstrumentId) -> None:
    """An order of ``instrument_id`` changed: whether the stops still cover its position is
    looked at again soon. Nothing is sent here."""
    ctx = strategy._get_context_from_instrument(instrument_id)
    if ctx is not None:
        strategy._shutdown_repair.wake(ctx)
        strategy._unprotected.wake(ctx)


def _is_protective_order(ctx: PairContext, client_order_id: ClientOrderId) -> bool:
    """Whether ``client_order_id`` is one of the stops or take-profits protecting
    ``ctx``'s position, as the strategy tracks them."""
    return (
        client_order_id in ctx.order_tracker.protection_order_ids
        or client_order_id in ctx.protective_slots.tracked_order_ids()
    )


class NautilusTradingStrategy(NautilusStrategyCore):
    """
    Abstract base strategy with common trading, risk, and position logic.

    Concrete strategies override the abstract methods (``calculate_signal`` etc.; see each
    ``@abstractmethod`` signature and the module docstring for the contract); filters /
    risk controls / position management are handled uniformly by this base class.

    Example:
        class SuperTrendStrategy(NautilusTradingStrategy):
            def on_strategy_start(self) -> None:
                self.supertrend = SuperTrendIndicator(...)
                self.register_indicator(self.supertrend)

            def calculate_signal(self, ctx: PairContext, bar: Bar) -> Signal:
                if self.supertrend.direction == 1:
                    return Signal.enter_long(price=bar.close, pair=ctx.pair)
                elif self.supertrend.direction == -1:
                    return Signal.enter_short(price=bar.close, pair=ctx.pair)
                return Signal.neutral(price=bar.close, pair=ctx.pair)
    """

    # InstrumentId-centric contract for per-bar subclass hooks: the business parameters
    # (after self) of any override must match the table below exactly and be ordinary
    # positional parameters -- ctx: PairContext carries .pair / .instrument_id. The full
    # signature is validated (not just the first parameter name) to close the gaps where
    # (self, ctx) missing a param, keyword-only, *args, or a wrong name would raise
    # TypeError only when _process_bar actually calls the hook.
    _CTX_HOOK_SIGNATURES = {
        "calculate_signal": ("ctx", "bar"),
        "on_pre_bar": ("ctx", "bar"),
        "on_post_bar": ("ctx", "bar"),
        "on_trade_closed": ("ctx", "realized_pnl"),
        "on_indicator_update": ("ctx", "bar"),
        "calculate_position_size": ("ctx", "signal"),
    }

    def __init_subclass__(cls, **kwargs: object) -> None:
        """Guard: forbid subclasses from overriding per-bar hooks with a pair-string or
        non-callable signature (fires along the whole inheritance chain)."""
        super().__init_subclass__(**kwargs)
        positional = (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.POSITIONAL_ONLY,
        )
        for name, expected in NautilusTradingStrategy._CTX_HOOK_SIGNATURES.items():
            method = cls.__dict__.get(name)
            if not callable(method):
                continue
            params = list(inspect.signature(method).parameters.values())[1:]  # drop self
            actual = tuple(p.name for p in params)
            kinds_ok = all(p.kind in positional for p in params)
            if actual != expected or not kinds_ok:
                raise TypeError(
                    f"{cls.__name__}.{name} signature must be (self, {', '.join(expected)}) "
                    f"(InstrumentId-centric contract, ctx: PairContext); current business "
                    f"params are {actual}. Use ctx.pair to build Signals and ctx.instrument_id "
                    f"for instrument operations."
                )

    @property
    def config(self) -> NautilusTradingStrategyConfig:
        """Typed config property.

        Python property overrides Cython read-only Actor.config for IDE navigation.
        """
        return self._strat_config

    def __init__(self, config: NautilusTradingStrategyConfig):
        """
        Initialize base strategy.

        Args:
            config: Strategy configuration with common sections
        """
        super().__init__(config)
        # Actor.config is a Cython read-only descriptor; store a typed reference
        # so Python-side access (self.config.trading, etc.) resolves the correct type.
        self._strat_config: NautilusTradingStrategyConfig = config

        # Global FilterManager (scope=global filters only; initialized by
        # FilterCoordinator.init_global, which this field-typed annotation references)
        self._global_filter_manager: FilterManager | None = None

        # Position size factors
        # base_size_factor: Global multiplier from config (always applied)
        # Per-pair size_reduction_factor is stored in PairContext to avoid cross-pair contamination
        self._base_size_factor = config.position.base_size_factor

        # Global-scope filter effects (no per-pair context): size factor folded into
        # per-pair sizing by FilterCoordinator.check_pair; delay window (ns) blocks all
        # entries until it elapses. Set by FilterCoordinator.check_global.
        self._global_size_factor: float = 1.0
        self._global_filter_delay_until: int = 0

        # Initialize shared modules
        self._position_sizer = PositionSizer(msgspec.structs.asdict(config.position))
        # Initialized by RiskControlCoordinator.init_risk_controls (on_start).
        self._risk_controller: RiskController | None = None
        self._order_calculator = OrderPriceCalculator(deep_asdict(config.risk.trade))
        self._risk_manager = RiskManager({})

        # Smart Hybrid SL/TP Mode state
        # Modes: EXCHANGE (all on exchange), TICK (all tick monitoring),
        # HYBRID (SL exchange + TP/trailing tick), NATIVE_TRAILING.
        # Validity is guaranteed by TradeRiskConfig.__post_init__ at construction
        # time; the config string maps 1:1 onto SLTPMode.
        self._mode: SLTPMode = SLTPMode(config.risk.trade.sl_tp_mode)

        # Layered warmup manager (bar buffering + checkpoint validation). State
        # persistence is delegated to the framework's on_save/on_load. Initialized in
        # on_start().
        self._warmup_manager: WarmupManager | None = None

        # Extracted coordinator components (self injected). Logic is cohered into the
        # components; the base-class methods / call sites delegate:
        #   EquityProvider      <- effective/actual/fallback/risk equity getters
        #   ConfigSummaryLogger <- config + active-config logging
        #   StartupValidator    <- startup config + initial-capital-vs-balance checks
        #   OrderReconciler     <- restart recovery / SL claim / orphan sweep / reject breaker
        #   TradeEventHandler   <- order/position event telemetry / tracker cleanup /
        #                          post-fill protection dispatch / close cleanup
        #   SLTPCoordinator     <- SL/TP submission / cancellation / break-even relocation
        #   TakeProfitCoordinator <- keeps the resting take-profit (exchange mode)
        #   UnprotectedCoordinator <- what no stop covers and the venue takes none for
        #   SpotShorts          <- a short the engine shows on a cash account
        #   EarlierSpotStops    <- a stop an earlier run left on a cash account
        #   ExecutionCoordinator <- tick routing + partial/trailing/full exit execution
        #   SizingCoordinator   <- position sizing: default notional + fixed-risk path
        #   FilterCoordinator   <- FilterManager wiring: global/per-pair init + check + MTF
        #   WarmupCoordinator   <- warmup lifecycle: init + historical request + gate + replay
        #   PairContextCoordinator <- per-pair context construction + on_start bootstrap
        #   SnapshotCoordinator <- snapshot lifecycle: save/load state + layered restore + YAML warm
        #   SignalExecutionCoordinator <- per-bar signal execution: entry/exit/manage dispatch
        #   RiskControlCoordinator <- RiskController lifecycle + per-bar risk gate
        # These components only hold a strategy reference and consume no runtime resource at
        # construction, so they are built in __init__ -- eliminating the pre-on_start None
        # window (a delegate called before construction would raise AttributeError).
        self._equity_provider = EquityProvider(self)
        self._config_logger = ConfigSummaryLogger(self)
        self._startup_validator = StartupValidator(self)
        self._reconciler = OrderReconciler(self)
        self._trade_event_handler = TradeEventHandler(self)
        self._sltp_coordinator = SLTPCoordinator(self)
        self._take_profits = TakeProfitCoordinator(self)
        self._unprotected = UnprotectedCoordinator(self)
        self._spot_shorts = SpotShorts(self)
        self._earlier_spot_stops = EarlierSpotStops(self)
        self._execution_coordinator = ExecutionCoordinator(self)
        self._sizing_coordinator = SizingCoordinator(self)
        self._filter_coordinator = FilterCoordinator(self)
        self._warmup_coordinator = WarmupCoordinator(self)
        self._pair_context_coordinator = PairContextCoordinator(self)
        self._snapshot_coordinator = SnapshotCoordinator(self)
        self._signal_execution_coordinator = SignalExecutionCoordinator(self)
        self._risk_control_coordinator = RiskControlCoordinator(self)
        self._protective_stops = ProtectiveStopCoordinator(self)
        self._checkpoint = CheckpointKeeper(self)
        self._shutdown_repair = ShutdownRepair(self)
        self._spot_release = SpotReleaseCoordinator(self)
        self._run_declaration: RunDeclaration | None = None
        self._checkpoint_directory: _Path | None = None
        self._earlier_run_declared = False
        self._kept_risk_state_required = False
        self._reconciliation_confirmed: str | None = None
        # Set when on_start begins: what the runner declares must be known before.
        self._started = False

        # The framework's on_load stashes the decoded snapshot here (on_load runs before
        # on_start, when contexts is still empty); once contexts are built,
        # SnapshotCoordinator.apply_loaded_snapshot() applies it once. _snapshot_restored
        # drives the state log.
        self._loaded_snapshot: dict[str, object] | None = None
        self._snapshot_restored: bool = False
        # One-shot warmup-complete gate: fires on_warmup_complete once all indicators are
        # ready, then short-circuits.
        self._warmup_complete_called: bool = False

        # Multi-pair support
        # The pair list is derived from config (config.trading.pairs is the single source
        # of truth), no longer cached into _pairs.
        # InstrumentId -> context map (initialized in on_start). Keyed by InstrumentId
        # (which includes the venue): the same pair string is two different instruments on
        # two exchanges, so a pair-string key would collide; and per bar/tick the lookup
        # drops from a linear scan to an O(1) dict.get.
        self._contexts: dict[InstrumentId, PairContext] = {}
        # Shared capital allocator (initialized in on_start if allocation configured)
        self._capital_allocator: CapitalAllocator | None = None

        # Risk limit log dedup: only log when reason changes
        self._last_risk_reason: str = ""

        # Order → signal_id mapping: a market order loses its tags in the cache once
        # filled (the venue's fill event carries none), so the link lives here too.
        self._order_signal_map: dict[str, str] = {}

        # Note: the reasons new risk is paused for live in NautilusStrategyCore.__init__
        # and are inherited through super().__init__(config); not redefined here.

    # ---- Abstract methods (subclasses must implement) ----

    @abstractmethod
    def on_strategy_start(self) -> None:
        """Initialize strategy-specific indicators and state.

        In ``sl_tp_mode: strategy`` this runs before the slot stops found at the venue are
        judged, and what it asks of the venue is refused (see ``on_start``). NautilusTrader's
        own ``close_position``, ``close_all_positions`` and ``market_exit`` are the exception:
        they are compiled code no check here sees, and what they send only reduces.
        """
        ...

    @abstractmethod
    def on_strategy_stop(self) -> None:
        """Clean up strategy resources."""
        ...

    @abstractmethod
    def calculate_signal(self, ctx: PairContext, bar: Bar) -> Signal:
        """Calculate trading signal from bar data for a pair's context."""
        ...

    # ---- Optional hooks (override as needed) ----

    def on_reset(self) -> None:
        """Optional hook: reset the strategy to its initial state.

        Here the checkpoint directory is let go and what the checkpoint kept of the run
        is dropped, so the strategy can be started again; a quarantine that could not be
        written to it is kept until it is. Subclasses that override this for their own
        state need not call it: a start does the same first. The shutdown declared with
        ``prepare_shutdown`` ends here too, the pause it set stays.
        """
        self._checkpoint.reset()
        self._risk_control_coordinator.keeper.close()
        self._shutdown_position_policy = None
        self._shutdown_repair.clear()

    def on_trade_closed(self, ctx: PairContext, realized_pnl: Decimal) -> None:
        """Optional hook: receive the trade result (realized PnL) after a position closes.

        Fires only **after** record_trade, capital release, SL/TP cleanup, and tracker
        reset have all completed -- placing it after cleanup is deliberate: if the hook
        raises, the failure is logged and the SL/TP cancellation and tracker reset are
        never affected. A slot state the hook changed before raising quarantines that
        instrument (``sl_tp_mode: strategy`` with a checkpoint). Intended for martingale /
        adaptive strategies that retune by trade result, avoiding an override of the heavy
        on_position_closed callback. Defaults to a no-op.
        """
        pass

    def on_pre_bar(self, ctx: PairContext, bar: Bar) -> None:
        """Hook: Pre-bar processing before filters and signals for a pair's context."""
        pass

    def on_post_bar(self, ctx: PairContext, bar: Bar) -> None:
        """Hook: Post-bar processing after position management for a pair's context."""
        pass

    def calculate_position_size(self, ctx: PairContext, signal: Signal) -> Decimal:
        """Hook: Calculate position size for a signal within a pair's context."""
        return self._sizing_coordinator.default_position_size(ctx, signal)

    def declare_run_environment(
        self, environment: str, *, use_reduce_only: bool | None = None
    ) -> None:
        """Say where this strategy's orders go: ``backtest``, ``sandbox``, ``testnet``
        or ``live``. A backtest also says whether its simulated venue enforces
        reduce-only orders (its ``use_reduce_only`` setting).

        Whoever runs the strategy calls this, once, before it trades. How a venue
        handles a replaced protective stop is registered per run environment, and a
        strategy cannot see which one it is in, so without a declaration a resting
        ``sl_tp_mode: strategy`` stop is never replaced.

        On a testnet or live venue ``sl_tp_mode: strategy`` is refused here, with
        ``VenueCapabilityNotRegistered``, unless the venue has been shown to accept a
        reduce-only close while the strategy's stops rest
        (``protective_replacement.REDUCE_ONLY_CLOSE_WITH_STOPS_RESTING``). Nothing has
        reached the venue by then, and a refused declaration is not kept.
        """
        self._refuse_after_start("declare_run_environment")
        declaration = RunDeclaration.of(environment, use_reduce_only=use_reduce_only)
        if self._run_declaration is not None and self._run_declaration != declaration:
            raise RuntimeError(
                f"run environment already declared as {self._run_declaration}; "
                f"refusing {declaration}"
            )
        if self._mode.uses_strategy_stops and declaration.environment in (
            RunEnvironment.TESTNET,
            RunEnvironment.LIVE,
        ):
            # The configuration already holds this mode to a perpetual connector, so the
            # account is a margin one by the connector; the cache is not read.
            key = self._close_capability_key(declaration, margin_account=True)
            if not reduce_only_close_measured(key):
                raise VenueCapabilityNotRegistered(key)
        self._run_declaration = declaration

    def _close_capability_key(
        self, declaration: RunDeclaration, *, margin_account: bool
    ) -> VenueKey:
        """The venue this strategy is declared to run on, as the capability tables key it."""
        return VenueKey(
            connector=str(self.config.trading.connector),
            margin_account=margin_account,
            hedging=self.config.oms_type == OmsType.HEDGING,
            environment=declaration.environment,
            use_reduce_only=declaration.use_reduce_only,
        )

    @property
    def run_declaration(self) -> RunDeclaration | None:
        """What the runner declared with ``declare_run_environment``, if anything."""
        return self._run_declaration

    def declare_checkpoint_directory(self, path: str | os.PathLike[str]) -> None:
        """Say where this strategy keeps what has to outlive it: its risk state (the peak,
        the day's loss, a drawdown stop) and, with ``sl_tp_mode: strategy``, the durable
        checkpoint of its slot stops. A run without one forgets all of it at a restart.

        Whoever runs the strategy calls this, once, before it starts, and only for a
        run declared ``testnet`` or ``live``: a backtest or sandbox keeps no position
        across a restart, and the checkpoint would only ever disagree with it. The
        directory must already exist, be a real directory owned by this user (or
        root) and writable by nobody else, under parents that are the same (a
        root-owned sticky parent excepted). The same directory may be declared again;
        another one is refused.
        """
        self._refuse_after_start("declare_checkpoint_directory")
        declaration = self._run_declaration
        if declaration is None or declaration.environment not in (
            RunEnvironment.TESTNET,
            RunEnvironment.LIVE,
        ):
            raise ValueError(
                "a checkpoint directory is only declared for a run declared testnet or live"
            )
        directory = check_directory(path)
        if self._checkpoint_directory is not None and self._checkpoint_directory != directory:
            raise RuntimeError(
                f"checkpoint directory already declared as {self._checkpoint_directory}; "
                f"refusing {directory}"
            )
        self._checkpoint_directory = directory

    def declare_earlier_run(self) -> None:
        """Say that this deployment ran before with a toolkit that keeps its risk state.

        Whoever runs the strategy calls this before it starts, if its own records say so.
        A start that then finds no risk state knows that it was lost, also when the whole
        directory is gone, and takes no new risk until the peak is reset. Without this a
        start that finds nothing kept and nothing open is taken for the first one."""
        self._refuse_after_start("declare_earlier_run")
        self._earlier_run_declared = True

    def require_kept_risk_state(self) -> None:
        """Say that this run may take risk only while its risk state is kept.

        Whoever runs a deployment whose state has to outlive a restart calls this before it
        starts. If no directory was declared then, the declaring went wrong: the start takes
        no new risk, and a reset of the peak is refused until there is one. Without this a
        run that has no directory only says that a restart forgets its state."""
        self._refuse_after_start("require_kept_risk_state")
        self._kept_risk_state_required = True

    @property
    def checkpoint_directory(self) -> _Path | None:
        """What the runner declared with ``declare_checkpoint_directory``, if anything."""
        return self._checkpoint_directory

    def declare_reconciliation_confirmed(self, venue: str) -> None:
        """Say that the node started with reconciliation on and saw ``venue``'s state.

        Only venues whose adapter fails the node's start when the start-up
        reconciliation query fails may be declared (``RECONCILIATION_CONFIRMING_VENUES``):
        for others a started node does not show that the query succeeded. Called
        before the strategy starts; the same venue may be declared again. It is about that
        one start: the same strategy started again goes without.
        """
        self._refuse_after_start("declare_reconciliation_confirmed")
        if venue not in RECONCILIATION_CONFIRMING_VENUES:
            known = ", ".join(sorted(RECONCILIATION_CONFIRMING_VENUES))
            raise ValueError(
                f"{venue!r} does not fail a node's start on a failed reconciliation; "
                f"only {known} can be declared"
            )
        if self._reconciliation_confirmed not in (None, venue):
            raise RuntimeError(
                f"reconciliation already confirmed for {self._reconciliation_confirmed}; "
                f"refusing {venue}"
            )
        self._reconciliation_confirmed = venue

    @property
    def reconciliation_confirmed(self) -> str | None:
        """The venue declared with ``declare_reconciliation_confirmed``, if any."""
        return self._reconciliation_confirmed

    def rests_exchange_protection(self) -> bool:
        """Whether this configuration puts a stop on the venue for every position it opens,
        which a runner preserving the positions at a stop may wait for.

        ``tick`` never does. ``strategy`` and ``hybrid`` always do: a slot without a price
        of its own and the hybrid safety stop are both placed at the ``max_loss_pct``
        bound. ``exchange`` does with a ``fixed`` or ``atr`` stop-loss and places none with
        any other method. ``native_trailing`` does while its ``trailing_pct`` is one the
        venue takes; outside that range no trailing stop is ever built."""
        trade = self.config.risk.trade
        if self._mode is SLTPMode.TICK:
            return False
        if self._mode is SLTPMode.EXCHANGE:
            return trade.stop_loss.method in ("fixed", "atr")
        if self._mode is SLTPMode.NATIVE_TRAILING:
            trailing_pct = Decimal(str(trade.stop_loss.trailing.trailing_pct))
            return NATIVE_TRAILING_MIN_PCT <= trailing_pct <= NATIVE_TRAILING_MAX_PCT
        return True

    def repair_protection(self) -> None:
        """Put back what the stops at the venue do not cover, for every instrument, while a
        shutdown preserves the positions: after ``prepare_shutdown("preserve")``, or once
        ``shutdown_incomplete()`` gave up a flatten. A runner calls this on every poll while
        it waits for the positions to be protected before it confirms the stop.

        It does nothing during a flatten, outside a shutdown, in ``tick`` mode, or for an
        instrument with no position or one its stops cover. Repairs of one instrument that
        submit are at least ten seconds apart, so asking often sends no more; between
        polls the instrument's own timer goes on (see ``coordinators.shutdown_repair``).
        One instrument's failure is logged and the others are repaired all the same."""
        if not self._shutdown_repair.preserving:
            return
        for ctx in list(self._contexts.values()):
            self._shutdown_repair.repair(ctx)

    def needs_protection(self, instrument_id: InstrumentId | str) -> bool:
        """Whether this strategy places a venue stop for what it holds on ``instrument_id``.

        False only for a holding too small for any order to sell -- dust, priced at the
        newest bar, the judgement its repairs and self-heal make -- for which it places
        none. A runner waiting for the positions to be covered need not wait for that
        one. True for an instrument it does not trade, holds nothing on, or holds more
        than once, and wherever that cannot be told."""
        try:
            key = (
                instrument_id
                if isinstance(instrument_id, InstrumentId)
                else InstrumentId.from_str(str(instrument_id))
            )
            ctx = self._contexts.get(key)
            if ctx is None:
                return True
            positions = [
                position
                for position in self.cache.positions_open(instrument_id=key)
                if not position.is_closed
            ]
            if len(positions) != 1:
                return True
            return not is_dust(self, ctx, Decimal(str(positions[0].quantity)))
        except Exception:  # noqa: BLE001 — what cannot be told is to be protected
            return True

    def confirm_instrument_flat(self, instrument_id: InstrumentId) -> bool:
        """An operator confirms that ``instrument_id`` has no position and none of this
        strategy's stops left at the venue; returns whether its quarantine was lifted.

        For a venue whose reconciliation nothing confirms (``declare_reconciliation_confirmed``)
        this is what ends the quarantine of an instrument whose position closed while the
        strategy was down. Refused while a position is open or a protective order rests:
        there is no way to end a quarantine that keeps the position.
        """
        if not self._mode.uses_strategy_stops:
            raise RuntimeError("confirm_instrument_flat() needs sl_tp_mode: strategy")
        if not self._started:
            raise RuntimeError("confirm_instrument_flat() needs a strategy that has started")
        return self._protective_stops.recovery.confirm_flat(instrument_id)

    def submit_order(
        self,
        order: Any,
        position_id: Any = None,
        client_id: Any = None,
        params: Any = None,
    ) -> Any:
        """Submit one order. For a quarantined instrument only the stop that covers what
        its position lacks and the closing order the strategy itself builds
        (``close_all_positions_with_fallback``, ``emergency_close``) go out; any other is
        refused, and False is returned as for an order refused locally. While a runner
        flattens before a stop, no slot order goes out. A runner's order gate may take an
        order and send it on here later: in ``sl_tp_mode: strategy`` a slot order its slot
        has forgotten by then is refused, and so is a closing order of the strategy's, an exit
        signal's included, that is not reduce-only and would do more than close what is held
        now. In that mode nothing goes out before the start has judged the stops it found,
        ``on_strategy_start`` included, except in a backtest or sandbox, where nothing is
        judged. No buy goes out for an instrument the engine shows a short of on a cash
        account (``coordinators.spot_shorts``)."""
        if self._spot_shorts.refuses(order) or self._checkpoint.refuses_order(
            order.instrument_id, order
        ):
            self._take_back(order)
            return False
        self._earlier_spot_stops.sent(order)
        super().submit_order(order, position_id, client_id, params)
        return None

    def submit_order_list(
        self,
        order_list: Any,
        position_id: Any = None,
        client_id: Any = None,
        params: Any = None,
    ) -> Any:
        """Submit a list of orders, or none of them if one is refused (see
        ``submit_order``). For a quarantined instrument that is any order but a guard. In
        ``sl_tp_mode: strategy`` it is, for any instrument, a closing order of the strategy's
        that is not reduce-only: such a close goes out by itself only. NautilusTrader takes a
        plain sequence of orders or an object that holds one as ``orders``."""
        orders = getattr(order_list, "orders", order_list)
        if any(
            self._spot_shorts.refuses(order)
            or self._checkpoint.refuses_order(order.instrument_id, order, listed=True)
            for order in orders
        ):
            for order in orders:
                self._take_back(order)
            return False
        for order in orders:
            self._earlier_spot_stops.sent(order)
        super().submit_order_list(order_list, position_id, client_id, params)
        return None

    def _take_back(self, order: Any) -> None:
        """``order`` was refused here and never goes out. Whoever asked for it may have been
        told otherwise: a runner's order gate takes an order now and sends it on later. What
        was noted of it as sent is taken back."""
        ctx = self._contexts.get(order.instrument_id)
        if ctx is None:
            return
        with self._checkpoint.event():
            if self._mode.uses_strategy_stops:
                self._protective_stops.on_withheld(ctx, order.client_order_id)
            self._reconciler.settle_withheld(ctx, order)

    def _close_position_with_fallback(self, position: Any) -> None:
        self._unprotected.position_is_being_closed(position.instrument_id)
        super()._close_position_with_fallback(position)

    def _close_order_built(self, order: Any) -> None:
        self._checkpoint.close_built(order)

    def _exit_order_built(self, order: Any) -> None:
        self._checkpoint.exit_built(order)

    def modify_order(
        self,
        client_order_id: ClientOrderId,
        quantity: Quantity | None = None,
        price: Price | None = None,
        trigger_price: Price | None = None,
        client_id: ClientId | None = None,
        params: dict[Any, Any] | None = None,
    ) -> None:
        """Change one order in place. Refused for a quarantined instrument, whose orders
        stay as they are, and until the start has judged the stops it found (see
        ``submit_order``). Slot stops are moved with ``protect()``, not with this."""
        if self._checkpoint.refuses_change([client_order_id]):
            return
        super().modify_order(client_order_id, quantity, price, trigger_price, client_id, params)

    def modify_orders(
        self,
        updates: Sequence[tuple[ClientOrderId, Quantity | None, Price | None, Price | None]] = (),
        client_id: ClientId | None = None,
        params: dict[Any, Any] | None = None,
    ) -> None:
        """Change several orders in place, or none of them if one may not be changed (see
        ``modify_order``). Each update names its order first."""
        if self._checkpoint.refuses_change([update[0] for update in updates]):
            return
        super().modify_orders(updates, client_id, params)

    def cancel_order(self, order: Any, client_id: Any = None, params: Any = None) -> None:
        """Cancel one order. A cancel of a slot order is written to the checkpoint
        first, and not sent if that cannot be written: slot orders only reduce, and
        one left resting is safer than one the checkpoint does not know is going. A
        runner flattening before a stop (``prepare_shutdown("flatten")``) is the
        exception: its cancels go out regardless. A cancel the slots have just written
        themselves goes out on that write.

        No order that only reduces is cancelled for a quarantined instrument, a slot order
        or not, unless as part of ``emergency_close``, of that runner's flatten or of the
        cleanup after its position closed. One that could add risk is. The same goes for
        every instrument until the start has judged the stops it found (see
        ``submit_order``), with no exception."""
        if not self._cancel_allowed(getattr(order, "client_order_id", order)):
            return
        super().cancel_order(order, client_id, params)

    def cancel_all_orders(
        self,
        instrument_id: InstrumentId,
        order_side: OrderSide | None = None,
        client_id: ClientId | None = None,
        strategy_only: bool = True,
        params: dict[Any, Any] | None = None,
    ) -> None:
        """Cancel this instrument's orders, slot orders written ahead first.

        The orders are the ones NautilusTrader cancels here: open, on their way to the
        venue, and held by the emulator. If the slot orders' cancels cannot be written,
        they stay and every other order is cancelled one by one. So it is for a
        quarantined instrument, whose orders that only reduce stay (see ``cancel_order``).
        """
        if not self._checkpoint.cancels_everything(instrument_id):
            strategy_id = self.strategy_id if strategy_only else None
            for order in _reached_by_cancel_of_all(
                self.cache, instrument_id, order_side, strategy_id
            ).values():
                self.cancel_order(order, client_id, params)
            return
        if self._slot_cancels_written(instrument_id, order_side, client_id, strategy_only, params):
            super().cancel_all_orders(instrument_id, order_side, client_id, strategy_only, params)

    def _slot_cancels_written(
        self,
        instrument_id: InstrumentId,
        order_side: OrderSide | None,
        client_id: ClientId | None,
        strategy_only: bool,
        params: dict[Any, Any] | None,
    ) -> bool:
        """Write ahead the cancels of the slot orders a cancel of all would reach.

        False when they could not be written: the other orders have then been
        cancelled one by one, and the slot orders stay.
        """
        ctx = self._contexts.get(instrument_id)
        if ctx is None or not self._checkpoint.active:
            return True
        reached = _reached_by_cancel_of_all(
            self.cache,
            instrument_id,
            order_side,
            self.strategy_id if strategy_only else None,
        )
        slot_ids = {
            order_id for order_id in reached if self._checkpoint.is_slot_order(ctx, order_id)
        }
        if not slot_ids or self._checkpoint.note_cancel(ctx, slot_ids):
            return True
        self.log.warning(
            f"[{ctx.pair}] Cancels of {len(slot_ids)} slot orders could not be "
            "written to the checkpoint; they stay, the other orders are cancelled",
            color=LogColor.YELLOW,
        )
        for order_id, order in reached.items():
            if order_id not in slot_ids:
                self.cancel_order(order, client_id, params)
        return False

    def cancel_orders(
        self,
        client_order_ids: Sequence[ClientOrderId],
        client_id: ClientId | None = None,
        params: dict[Any, Any] | None = None,
    ) -> None:
        """Cancel several orders, each judged on its own as for ``cancel_order``: a slot
        order's cancel is written to the checkpoint first, and not sent if that cannot be
        written, and what only reduces a quarantined instrument's position stays."""
        allowed = [order_id for order_id in client_order_ids if self._cancel_allowed(order_id)]
        if allowed:
            super().cancel_orders(allowed, client_id, params)

    def _emergency_close_position(self, position: Position) -> None:
        """Close one position of ``emergency_close`` (see the base class). The cancels
        of its instrument's stops go out even while the checkpoint cannot be written:
        an operator is closing the position, and a resting stop would only get in the
        close's way. Other instruments' stops wait for their own turn. A stop an earlier run
        left on a cash account stays: it covers coins this close does not sell."""
        with self._checkpoint.cancels_exempt(position.instrument_id):
            if not self._kept_of(position.instrument_id):
                super()._emergency_close_position(position)
                return
            try:
                self._cancel_all_but_kept(position.instrument_id)
            except Exception as exc:  # noqa: BLE001 - the close is still tried
                self.log.error(f"emergency_close cancel failed: error_type={type(exc).__name__}")
            try:
                self._close_position_with_fallback(position)
            except Exception as exc:  # noqa: BLE001 - never propagates, as in the base class
                self.log.error(f"emergency_close failed: error_type={type(exc).__name__}")

    def emergency_close(self) -> None:
        """Close all open positions, best effort (see the base class). On a cash account that is
        what the engine has a position for. Coins it has none for, as after a start, are not
        sold and keep their stops, and that is logged as an error."""
        try:
            unsold = self._earlier_spot_stops.unsold()  # before the closes change the account
        except Exception as exc:  # noqa: BLE001 - nothing here may keep a close from going out
            unsold = [f"emergency_close could not read the account: {type(exc).__name__}"]
        super().emergency_close()
        for line in unsold:
            self.log.error(line, color=LogColor.RED)

    def _kept_of(self, instrument_id: InstrumentId) -> list[Order]:
        """The stops an earlier run left on this instrument that still cover coins."""
        ctx = self._contexts.get(instrument_id)
        try:
            return [] if ctx is None else self._earlier_spot_stops.resting(ctx)
        except Exception as exc:  # noqa: BLE001 - asked where a close must go out all the same
            self.log.error(f"earlier_spot_stops failed: error_type={type(exc).__name__}")
            return []

    def _cancel_all_but_kept(self, instrument_id: InstrumentId) -> None:
        """Cancel this strategy's orders on the instrument, but for ``_kept_of``."""
        kept = {order.client_order_id for order in self._kept_of(instrument_id)}
        if not kept:
            self.cancel_all_orders(instrument_id)
            return
        reached = _reached_by_cancel_of_all(self.cache, instrument_id, None, self.strategy_id)
        for order_id, order in reached.items():
            if order_id not in kept:
                self.cancel_order(order)

    def earlier_spot_stops(self) -> tuple[ClientOrderId, ...]:
        """The stops an earlier run of this strategy left on a cash account that still cover
        coins, for which the engine has no position. A runner that cancels this strategy's
        orders, to close it or to stop it, leaves these: what it sells is the position. Reads
        only and never raises."""
        return tuple(
            order.client_order_id
            for instrument_id in self._contexts
            for order in self._kept_of(instrument_id)
        )

    def _cancel_allowed(self, order_id: Any) -> bool:
        """Whether a cancel of ``order_id`` may go out: anything but an order that only
        reduces a quarantined instrument's position and a slot order whose cancel could not
        be written to the checkpoint. The quarantine is asked first, so that nothing is
        written for a cancel that is not sent."""
        order = self.cache.order(order_id)
        if order is not None and self._checkpoint.refuses_cancel(
            order.instrument_id, {str(order_id)}
        ):
            return False
        if not self._checkpoint.active:
            return True
        ctx = self._contexts.get(order.instrument_id) if order is not None else None
        if ctx is None or not self._checkpoint.is_slot_order(ctx, order_id):
            return True
        if self._checkpoint.take_written_cancel(order_id):
            return True
        if self._checkpoint.note_cancel(ctx, [order_id]):
            return True
        self.log.warning(
            f"[{ctx.pair}] The cancel of slot order {order_id} could not be written to the "
            "checkpoint; it is not sent and the order stays",
            color=LogColor.YELLOW,
        )
        return False

    def _refuse_after_start(self, what: str) -> None:
        if self._started:
            raise RuntimeError(f"{what} must be called before the strategy starts")

    def protective_stop_price(
        self, ctx: PairContext, slot: str, average_entry: Decimal
    ) -> Decimal | None:
        """Hook (``sl_tp_mode: strategy``): the first stop price of a slot.

        Called when a slot's first entry fills. ``slot`` is ``"position"`` for the
        stop covering the whole position, else the part slot named by the entry
        signal's ``protective_slot`` metadata. ``average_entry`` is what the slot's own
        entries cost. Returning None protects the slot at the ``max_loss_pct`` bound,
        which also caps any price returned here.
        """
        return None

    def protect(
        self,
        ctx: PairContext,
        stop_price: Decimal,
        *,
        slot: str = POSITION_SLOT,
        loosen_reason: str | None = None,
    ) -> StopDecision:
        """Move a slot's exchange stop to ``stop_price`` (``sl_tp_mode: strategy``).

        A stop may be tightened; loosening it needs ``loosen_reason``. No price may be
        looser than ``average entry x (1 - max_loss_pct)`` for a long (``1 +`` for a
        short); a looser one is held to that bound. The returned decision says what
        was done and why.
        """
        if not self._mode.uses_strategy_stops:
            raise RuntimeError("protect() needs sl_tp_mode: strategy")
        with self._checkpoint.event():
            return self._protective_stops.protect(
                ctx, stop_price, slot=slot, loosen_reason=loosen_reason
            )

    def get_snapshot_indicators(self) -> dict[str, object]:
        """
        Hook: Return indicators to snapshot.

        Override this method to specify which indicators should be included
        in state snapshots. Each indicator must implement to_snapshot() and
        from_snapshot() methods.

        Returns:
            Dictionary mapping indicator names to indicator instances.

        Example:
            def get_snapshot_indicators(self) -> dict:
                return {"supertrend": self.supertrend}
        """
        return {}

    def get_snapshot_state(self) -> dict[str, object]:
        """
        Hook: Return strategy-specific state to snapshot.

        Override this method to specify additional strategy state that should
        be persisted in snapshots (e.g., prev_trend, entry_count).

        Returns:
            Dictionary of strategy state to persist.

        Example:
            def get_snapshot_state(self) -> dict:
                return {"prev_trend": self._prev_trend}
        """
        return {}

    def restore_from_snapshot(self, snapshot: dict[str, object]) -> bool:
        """
        Hook: Restore strategy state from snapshot.

        Override this method to restore strategy-specific state from a
        previously saved snapshot.

        Args:
            snapshot: Snapshot dictionary containing indicators and state.

        Returns:
            True if restore succeeded, False otherwise.

        Example:
            def restore_from_snapshot(self, snapshot: dict) -> bool:
                try:
                    if "supertrend" in snapshot.get("indicators", {}):
                        self.supertrend.from_snapshot(snapshot["indicators"]["supertrend"])
                    state = snapshot.get("state", {})
                    self._prev_trend = state.get("prev_trend", 0)
                    return True
                except Exception as exc:
                    self.log.error(f"snapshot restore failed: {exc}")
                    return False
        """
        return False

    # ---- Framework state persistence (native on_save/on_load) ----

    def on_save(self) -> dict[str, bytes]:
        """Framework lifecycle hook: serialize strategy state (body in SnapshotCoordinator).

        Native ``Actor.on_save`` is dispatched by name, so this thin shell stays on
        the Strategy class. Best-effort: a serialization failure is logged and yields
        an empty state rather than crashing the framework persistence cycle.
        """
        try:
            return self._snapshot_coordinator.save_state()
        except Exception as exc:
            self.log.warning(f"on_save failed: {exc}")
            return {}

    def on_load(self, state: dict[str, bytes]) -> None:
        """Framework lifecycle hook: decode + stash loaded snapshot (body in SnapshotCoordinator).

        Native ``Actor.on_load`` is dispatched by name, so this thin shell stays on
        the Strategy class. ``SnapshotCoordinator.apply_loaded_snapshot()`` applies the
        stashed snapshot once contexts are built. Best-effort: failures are logged.
        """
        try:
            self._snapshot_coordinator.load_state(state)
        except Exception as exc:
            self.log.warning(f"on_load failed: {exc}")

    # ---- Config logging ----

    def _log_config_summary(self) -> None:
        """Log expected configuration before initialization (delegates to ConfigSummaryLogger)."""
        self._config_logger.log_config_summary()

    def _log_active_config(self) -> None:
        """Log active configuration after initialization (delegates to ConfigSummaryLogger)."""
        self._config_logger.log_active_config()

    # ---- Startup validation ----

    def _validate_startup_config(self) -> None:
        """Startup configuration sanity check (thin delegate to StartupValidator)."""
        self._startup_validator.validate_startup_config()

    def _validate_initial_capital_vs_balance(self) -> None:
        """initial_capital vs actual-balance check (thin delegate to StartupValidator)."""
        self._startup_validator.validate_initial_capital_vs_balance()

    # ---- Lifecycle methods (common implementation) ----

    def on_start(self) -> None:
        """Initialize strategy with multi-pair support.

        Note: this method owns its full initialization flow (filters / risk / warmup
        manager) and deliberately does not call super().on_start(). The ready file is
        written by on_warmup_complete() once warmup finishes, not at the end of on_start.
        Snapshot state persistence is driven by the framework's Actor.on_save/on_load
        (SnapshotManager/SnapshotHelper have been removed).

        A declared checkpoint directory is locked before anything else: a second
        writer refuses to start. Should the start fail after that, the lock is let go,
        so a later start can take it.

        In ``sl_tp_mode: strategy`` what ``on_strategy_start`` does to the venue waits for
        step 8 to judge the slot stops it finds: until then no order is sent or changed and
        nothing that only reduces is cancelled, for any instrument (``submit_order`` returns
        False). An entry left resting may be cancelled. One exception: NautilusTrader's own
        calls that close a position (``close_position``, ``close_all_positions``,
        ``market_exit``) are compiled code that does not come by ``submit_order``, and
        ``close_all_positions_with_fallback`` and ``emergency_close`` use them for their
        reduce-only form. What those send goes out at once, and only reduces. A backtest or
        sandbox keeps no position across a restart and is not held to this.

        A start that fails in this mode leaves the strategy as one told to preserve its
        positions, unless a shutdown was declared by then: the engine stops it next, and
        ``on_stop`` keeps what protects a position. If it failed before step 8 was over, the
        above goes on until a reset or the next start; only a declared ``flatten`` and
        ``emergency_close`` cancel and close all the same.
        """
        if self._started:
            # Only a reset leads to a second start, and a subclass's own on_reset may
            # not have ended the last run's shutdown. What was confirmed of the venue then
            # says nothing of what it holds now.
            self._shutdown_position_policy = None
            self._reconciliation_confirmed = None
        self._shutdown_repair.clear()
        self._started = True
        judges = self._judges_its_start()
        judged = False
        try:
            self._open_checkpoint()
            if judges:
                self._checkpoint.hold_until_judged()

            # Step 1: log expected configuration before initialization
            self._log_config_summary()

            # 1. Initialize global components
            self._filter_coordinator.init_global()
            self._risk_control_coordinator.init_risk_controls()

            # 2. Create context and initialize execution components for each pair
            self._pair_context_coordinator.setup_pairs()

            # 2b. Before anything trades: the base a cash account already holds below one
            # step is not this run's to sell.
            self._pair_context_coordinator.record_spot_reserves()

            # 3. Initialize capital allocator
            self._init_capital_allocator()

            # 4. Initialize warmup manager (bar buffering + checkpoint validation)
            self._warmup_coordinator.init_manager()

            # 5. Call strategy hook
            self.on_strategy_start()

            # 6. Request historical data (warmup)
            self._warmup_coordinator.request_historical_data()

            # 7. Subscribe to tick data (if enabled)
            self._pair_context_coordinator.subscribe_ticks()

            # 7b. Subscribe the prices the guards value positions at. Not optional and not
            # tied to the tick config above: the snapshot the notional cap, the snapshot
            # publisher and the fallback breaker all read is unreliable without it whenever a
            # position is open. A stream step 7 already took is not subscribed again.
            self._pair_context_coordinator.subscribe_mark_prices()

            # 8. Recover from existing positions. Slot numbering continues above what the
            # checkpoint saw. Until recovery has judged the slots by it nothing is committed,
            # whatever the steps above did; then the start's checkpoint is written.
            with self._checkpoint.event():
                self._checkpoint.restore_numbering()
                self._reconciler.recover_from_existing_positions()
                self._checkpoint.after_recovery()
            self._checkpoint.start_judged()
            judged = True

            self.log.info(
                f"Strategy started: {len(self._contexts)} pairs, sl_tp_mode={self._mode.value}",
                color=LogColor.GREEN,
            )

            # Warn if tick mode has no stop loss protection
            if self._mode is SLTPMode.TICK:
                has_sl = self.config.risk.trade.stop_loss.method != "none"
                if has_sl:
                    self.log.warning(
                        "sl_tp_mode='tick': Stop loss is configured but NOT submitted to exchange. "
                        "Tick monitoring only handles take profit. Positions have NO stop loss "
                        "protection until trailing stop activates. Consider 'hybrid' mode for "
                        "exchange-level safety SL.",
                        color=LogColor.RED,
                    )

            # 9. Validate startup configuration
            self._validate_startup_config()

            # Step 2: log the actually-active configuration after initialization
            self._log_active_config()
        except BaseException:
            if judges and not judged:
                # Opening the checkpoint may be what failed, before anything was held back.
                self._checkpoint.hold_until_judged()
            self._checkpoint.start_failed()
            self._checkpoint.close()
            self._risk_control_coordinator.keeper.close()
            if self._mode.uses_strategy_stops and self._shutdown_position_policy is None:
                # The engine stops a strategy whose start failed. Nobody has said what
                # becomes of its position, and its stops are what protects it.
                self._shutdown_position_policy = "preserve"
            raise

    def _judges_its_start(self) -> bool:
        """Whether a start judges the slot stops it finds. It does wherever a position is
        there after the run that opened it: not in a backtest or sandbox."""
        return self._mode.uses_strategy_stops and not self._protective_stops.recovery.goes_by_ids

    def _open_checkpoint(self) -> None:
        """Open the declared checkpoint directory, if this mode uses one."""
        if self._checkpoint_directory is None:
            # A second start judges what is there anew: a subclass's own on_reset may not
            # have dropped what the first one held.
            self._checkpoint.reset()
        elif self._mode.uses_strategy_stops:
            self._checkpoint.open(self._checkpoint_directory)

    def on_stop(self) -> None:
        """Clean up all pair contexts.

        This method deliberately does not call ``super().on_stop()`` (consistent with
        ``on_start``, it owns its full cleanup flow). The ready file is removed explicitly
        at the end of the method so the sidecar ``/health`` no longer reports
        ``ready=True`` after the strategy stops. What the cleanup does to slot orders is
        one checkpoint event.

        A run can end without its runner having asked for it: it failed, was cancelled, or
        something in it asked the engine to shut down. Then nothing was declared with
        ``prepare_shutdown``. In ``sl_tp_mode: strategy``, except in a backtest or sandbox,
        what protects a position is kept as under ``preserve``: it outlives the run, and
        nothing runs that would protect it otherwise. Only a declared ``flatten`` cancels
        every order there.
        """
        policy = self._shutdown_position_policy
        if policy is None and self._judges_its_start():
            policy = "preserve"
        self._shutdown_repair.stop()
        self._spot_release.clear()
        for ctx in self._contexts.values():
            self._unprotected.clear(ctx)
        with self._checkpoint.event():
            # snapshot-on-stop has been removed -- state is persisted by the framework via
            # on_save at trader.save() (stop/dispose) time (when save_state is enabled).

            # Clean up each pair
            for _, ctx in self._contexts.items():
                if policy == "preserve":
                    # A stopped live process must not leave future entry intent resting,
                    # but canceling protection would turn a deliberately preserved position
                    # into an unprotected one. Protection is told apart by what the venue
                    # records, because this also runs after a restart, when the tracker
                    # holds nothing: reduce-only, or on a cash account this strategy's sell.
                    # An order the venue has not answered yet, or one the emulator holds, is
                    # judged alike: it may rest and fill once nothing runs here.
                    cash_account = read_cash_account(
                        self.cache, ctx.instrument_id, self.log.warning
                    )
                    strategy_id = self.strategy_id if cash_account else None
                    for order in _reached_by_cancel_of_all(
                        self.cache, ctx.instrument_id, None, None
                    ).values():
                        if not order_only_reduces(
                            order, cash_account=cash_account, strategy_id=strategy_id
                        ):
                            self.cancel_order(order)
                else:
                    self._cancel_all_but_kept(ctx.instrument_id)

                # Unsubscribe from bar data
                self.unsubscribe_bars(ctx.bar_type)

            # Release the pricing and tick-monitoring streams the start subscribed
            self._pair_context_coordinator.unsubscribe_streams()

            # Call strategy hook
            self.on_strategy_stop()

            # Ensure the ready file is removed so the sidecar /health stops reporting
            # ready=True after shutdown. Kept local because we deliberately skip
            # super().on_stop() (see the method docstring).
            try:
                _Path(self._ready_file).unlink(missing_ok=True)
                self._ready = False
            except OSError as exc:
                self.log.warning(f"[READY] Failed to remove ready file on stop: {exc}")

            self.log.info(f"Strategy stopped: {len(self._contexts)} pairs", color=LogColor.YELLOW)

    def on_dispose(self) -> None:
        """The strategy is done with: let go of the checkpoint directory's lock.

        A subclass that overrides this must call ``super().on_dispose()``. The lock is let go
        nowhere else once the run is over, so without it no later run in the same process can
        take the directory, and each fails at its start until the process ends."""
        self._checkpoint.close()
        self._risk_control_coordinator.keeper.close()

    def unowned_entry_orders(self) -> list[Order]:
        """Entry orders found at the start that this strategy does not follow and that can
        still fill. The runner holds new exposure and raises an alert while there are any."""
        return [
            order for ctx in self._contexts.values() for order in unowned_entry_orders(self, ctx)
        ]

    def take_unfollowed_fills(self) -> list[tuple[ClientOrderId, InstrumentId]]:
        """The orders not followed here whose fill added to a position since the last call.
        The runner raises an alert for each; the position is protected already."""
        taken = []
        for ctx in self._contexts.values():
            taken += ctx.unfollowed_fills
            ctx.unfollowed_fills.clear()
        return taken

    def _on_bar_risk_hygiene(self, bar: Bar) -> None:
        """Risk hygiene that runs even during soft pause and before warmup.

        Order reconciliation (orphan sweep + native-trailing self-heal) depends only on
        live order/position state, not on indicator warmup, so it must run for any bar
        with a known context. Gating it behind ``warmed_up`` would leave a hot-restarted
        position unprotected for the whole warmup window.

        The drawdown baseline is sampled here for the same reason: it is an
        observation, not a decision. Sampling it inside the admission check tied it
        to there being a candidate entry whose direction is allowed, so a run-up
        during a hold never entered the mark and the give-back that followed was
        measured from wherever equity happened to be at the next entry.
        """
        # It is the account's, so it is read whatever instrument the bar is of.
        self._risk_control_coordinator.observe_equity()
        ctx = self._get_context_from_instrument(bar.bar_type.instrument_id)
        if ctx is None:
            return
        # A bar is two checkpoint events: this hygiene is committed first, then the
        # decision (on_core_bar). Each is whole on its own, so an indicator that fails
        # in the decision does not undo what the hygiene settled, while a failure here
        # is judged against what this hygiene changed.
        with self._checkpoint.event():
            self._spot_release.advance(ctx)
            self._reconciler.sweep_stale_orders_for_pair(ctx)
            self._signal_execution_coordinator.holds_several_positions(ctx)
            if self._spot_shorts.at(ctx.instrument_id) is not None:
                self._unprotected.clear(ctx)
                return
            self._earlier_spot_stops.cancel_resting_entry(ctx)
            self._reconciler.ensure_exchange_sl_protection(ctx)
            self._take_profits.maintain(ctx)
            self._reconciler.ensure_native_trailing_protection(ctx)
            if self._mode.uses_strategy_stops:
                self._protective_stops.maintain(ctx)
            self._unprotected.wake(ctx)

    def _on_bar_in_shutdown(self, bar: Bar) -> None:
        """Keep the stops up while the shutdown lasts, in every mode that rests one on the
        venue: a position that is preserved, or left by a flatten that did not finish, is
        protected by nothing else. During a flatten the position is being closed and nothing
        is placed. The repair is paced as any other while a shutdown lasts
        (``coordinators.shutdown_repair``)."""
        ctx = self._get_context_from_instrument(bar.bar_type.instrument_id)
        if ctx is None or self._checkpoint.flattening:
            return
        with self._checkpoint.event():
            self._shutdown_repair.repair(ctx, on_bar=True)

    def prepare_shutdown(self, position_policy: str) -> None:
        super().prepare_shutdown(position_policy)
        self._spot_release.shutdown_declared(position_policy)

    def _spot_exit_waits(self, position: Position, quantity: Decimal) -> bool:
        ctx = self._get_context_from_instrument(position.instrument_id)
        return ctx is not None and self._spot_release.begin(
            ctx, quantity, lambda: self._close_position_with_fallback(position)
        )

    def shutdown_incomplete(self) -> None:
        """The runner gave up on its flatten (see the base class). Every position still open
        is covered again before this returns, by what it holds now, in every mode that rests
        a stop on the venue: whatever held a repair back before the flatten is let go, since
        the runner has just cancelled the stops it judged. A close still on its way may fill
        beside the stop, which only reduces. What is still missing afterwards is repaired as
        while any shutdown preserves a position.

        After a start that failed before it judged what it found, the slots say nothing of
        what is held. Every position still open is then quarantined for the rest of the run
        and guarded: at the stop price the checkpoint has for it or one from its average,
        whichever is tighter, and only for what the strategy's stops at the venue leave open.

        One case is beyond this. A close in its plain form, not reduce-only, that already
        reached the venue cannot be held back from here: if the stop closes the position
        first, that close opens the other side. One a runner's order gate still has is
        measured when it is sent on, and refused if it would.

        The next ``prepare_shutdown("flatten")`` cancels and closes anew."""
        flattening = self._checkpoint.flattening
        super().shutdown_incomplete()
        if not flattening:
            return
        with self._checkpoint.event():
            if self._mode.uses_strategy_stops and self._checkpoint.never_judged:
                self._protective_stops.recovery.hold_unjudged()
            for ctx in list(self._contexts.values()):
                self._shutdown_repair.restart(ctx)
                if self._mode.uses_strategy_stops:
                    self._shutdown_repair.repair(
                        ctx,
                        heal=self._protective_stops.cover_after_flatten,
                        what="covering the position after a flatten",
                    )
                else:
                    self._shutdown_repair.repair(ctx)

    def on_core_bar(self, bar: Bar) -> None:
        """Route bar to corresponding pair context, as one checkpoint event: the bar's
        second, after its hygiene's."""
        with self._checkpoint.event():
            self._process_bar(bar)

    def _process_bar(self, bar: Bar) -> None:
        """Core bar processing logic.

        Filters and risk limits gate *entries only*. Signal generation, exits, and
        position management always run -- a blocked entry filter or a paused risk
        controller must never suppress a reversal/exit or strand an open position.
        Direction-aware filters are checked after the signal direction is known, so a
        short entry is gated against short thresholds rather than long ones.
        """
        # 1. Identify trading pair (O(1) lookup; pair is derived from ctx for downstream
        #    business/logging use)
        ctx = self._get_context_from_instrument(bar.bar_type.instrument_id)
        if ctx is None:
            return
        pair = ctx.pair

        # 2. Warmup gate FIRST (buffer during warmup, short-circuit until ready;
        # also writes the one-shot ready signal once all indicators are initialized)
        if self._warmup_coordinator.handle_warmup_gate(ctx, bar):
            return

        # 3. Pre-bar hook
        self.on_pre_bar(ctx, bar)

        # 4. Handle MTF bars (multi-timeframe feeds short-circuit the pipeline)
        if self._filter_coordinator.handle_mtf_bar(ctx, bar):
            return

        # 5. Update filter state every bar (gating happens at the entry branch below)
        self._filter_coordinator.update_global(bar)
        self._filter_coordinator.update_pair(ctx, bar)

        # 6. Calculate signal (always -- exits/reversals are never suppressed by gates)
        signal = self.calculate_signal(ctx, bar)
        # safety net: ensure signal.pair is correct even if a subclass forgot to set it
        signal.pair = ctx.pair
        metadata_str = (
            ", ".join(f"{k}={v}" for k, v in signal.metadata.items()) if signal.metadata else ""
        )
        self.log.info(
            f"[{pair}] Signal: {signal.direction.name} | "
            f"price={bar.close} | strength={signal.strength:.2f}"
            + (f" | {metadata_str}" if metadata_str else "")
        )

        # 6b. Give the signal an id so the orders it produces can be traced back to it.
        # Unconditional: it used to be gated on a publisher that no longer exists, which
        # meant the link was only ever recorded when an env var happened to be set.
        if signal.is_actionable():
            signal.metadata["_signal_id"] = generate_signal_id()

        # 7. Process signal. Exits bypass entry filters and risk limits; entries are
        # gated by direction permission, risk limits, and direction-aware filters.
        if signal.is_actionable():
            if signal.is_exit():
                self._signal_execution_coordinator.execute_exit_for_pair(ctx, signal, bar)
            elif self._is_direction_allowed(signal.direction) and self._entry_gates_pass(
                ctx, bar, signal.direction
            ):
                size = self.calculate_position_size(ctx, signal)
                self._signal_execution_coordinator.execute_entry_for_pair(ctx, signal, size, bar)

        # 8. Manage positions for this pair (SL/TP/trailing -- always, never gated)
        self._signal_execution_coordinator.manage_positions_for_pair(ctx, bar)

        # 9. Post-bar hook
        self.on_post_bar(ctx, bar)

        # per-bar snapshot saving has been removed -- state is now persisted by the
        # framework's on_save (at trader.save() on stop/dispose).

    def _entry_gates_pass(self, ctx: PairContext, bar: Bar, direction: SignalDirection) -> bool:
        """Risk limits + risk-equity reliability + global/per-pair filters that gate a
        candidate entry.

        Short-circuit so a failing earlier gate skips the rest. ``check_risk_limits``
        evaluates the mark-to-market equity; if that equity is unreliable (unpriced
        positions / lookup failure) new entries are blocked fail-closed — exits and
        position management bypass this gate entirely. Direction-aware filters
        (momentum) receive ``direction`` and read the matching long/short band.
        """
        if not self._risk_control_coordinator.check_risk_limits(bar.ts_event):
            return False
        if not self._equity_provider.is_risk_equity_reliable():
            self.log.warning(
                "[RISK] Risk equity is unreliable (unpriced position / fetch failure); new "
                "entries are blocked, while exits and position management are unaffected."
            )
            return False
        return self._filter_coordinator.check_global(
            bar, direction
        ) and self._filter_coordinator.check_pair(ctx, bar, direction)

    def _is_direction_allowed(self, direction: SignalDirection) -> bool:
        """Check if signal direction is allowed by config."""
        trading = self.config.trading
        if direction == SignalDirection.ENTER_LONG and not trading.enable_long:
            return False
        if direction == SignalDirection.ENTER_SHORT and not trading.enable_short:
            return False
        return True

    def _get_effective_capital(self) -> Decimal:
        """Capital basis for position sizing (delegates to EquityProvider)."""
        return self._equity_provider.get_effective_capital()

    def _get_actual_balance(self) -> Decimal:
        """Available quote-currency balance (delegates to EquityProvider)."""
        return self._equity_provider.get_actual_balance()

    def _fallback_capital(self) -> Decimal:
        """Configured initial_capital fallback (delegates to EquityProvider)."""
        return self._equity_provider.fallback_capital()

    def _get_risk_equity(self) -> Decimal:
        """Risk-control mark-to-market equity basis (delegates to EquityProvider)."""
        return self._equity_provider.get_risk_equity()

    def _get_tick_monitoring_config(self) -> TickMonitoringConfig:
        """Get tick monitoring config if available."""
        return self.config.risk.tick_monitoring

    def _is_tick_monitoring_enabled(self) -> bool:
        """Check if tick monitoring is enabled."""
        return self._get_tick_monitoring_config().enabled

    def on_indicator_update(self, ctx: PairContext, bar: Bar) -> None:
        """
        Hook: Update strategy-specific indicators with a bar.

        Called during buffered bar replay to keep indicators up-to-date.
        Subclasses should override to update their custom indicators.

        Note: NautilusTrader's registered indicators (ATR, etc.) are updated
        automatically. This hook is for custom indicator updates.

        Args:
            ctx: PairContext for the pair (carries .pair / .instrument_id)
            bar: Bar to process
        """
        pass  # Subclasses can override if needed

    # ---- Components exposed to subclasses ----

    @property
    def position_sizer(self) -> PositionSizer:
        """Position calculator, available for subclasses to compute position sizes."""
        return self._position_sizer

    @property
    def order_calculator(self) -> OrderPriceCalculator:
        """Order price calculator, available for subclasses to compute SL/TP prices."""
        return self._order_calculator

    @property
    def risk_controller(self) -> RiskController | None:
        """Risk controller, available for subclasses to check risk status."""
        return self._risk_controller

    # ---- The stop after the maximum drawdown ----

    @property
    def drawdown_stop(self) -> DrawdownStop | None:
        """Why, since when and at what equity no new position is opened, or None.

        At ``max_drawdown`` below the peak the strategy opens nothing any more; what is open
        is managed as before. That holds over a recovery, a new day and a restart, in a
        backtest too: there this says after the run whether and when it happened."""
        controller = self._risk_controller
        return None if controller is None else controller.drawdown_stop

    @property
    def risk_state_kept(self) -> bool:
        """Whether the peak, the day's loss and a drawdown stop outlive this run."""
        return self._risk_control_coordinator.keeper.keeps

    def unprotected_positions(self) -> tuple[UnprotectedPosition, ...]:
        """The open positions, or parts of them, that no stop at the venue covers, since when
        and why. For whoever runs the strategy to ask at any time: it reads only, sends
        nothing, and never raises.

        A stop just sent is not missing yet, and one that never was to be (``not_configured``)
        is told apart. While there is one of the others the strategy opens nothing new."""
        try:
            return self._unprotected.report()
        except Exception as exc:  # noqa: BLE001 — a question must not harm what is asked about
            self.log.error(f"unprotected_positions failed: error_type={type(exc).__name__}")
            return ()

    def false_spot_shorts(self) -> tuple[FalseSpotShort, ...]:
        """The shorts the engine shows on a cash account, which there cannot be: coins were
        sold that it had no position for. For whoever runs the strategy to ask at any time: it
        reads only, sends nothing, and never raises.

        While there is one, nothing buys that instrument through this strategy, nothing closes
        that position and no entry goes out. It ends with a start, once somebody has looked at
        the account."""
        try:
            return self._spot_shorts.report()
        except Exception as exc:  # noqa: BLE001 — a question must not harm what is asked about
            self.log.error(f"false_spot_shorts failed: error_type={type(exc).__name__}")
            return ()

    def preview_drawdown_reset(self) -> PeakResetPreview:
        """What ``reset_drawdown_peak`` would do now: the peak it replaces, what the account
        is worth, how far that is below the peak, and whether new positions wait for the
        next day. To be shown to whoever confirms it. Raises ``PeakResetRefused`` where the
        reset would be refused."""
        return self._risk_control_coordinator.preview_reset()

    def reset_drawdown_peak(self, *, operator: str, reason: str) -> PeakResetPreview:
        """End the drawdown stop: take what the account is worth now for its peak.

        This grants the whole ``max_drawdown`` once more, counted from here. It is a
        person's decision and is only for a command that person gives to the runner; nothing
        in the toolkit calls it. The day's loss, the losing streak and a pause are left as
        they are. Where the stop came from a risk state that could not be read, today's loss
        went with it, and new positions wait for the next day.

        Who did it and why is kept with the state. Raises ``PeakResetRefused``, and changes
        nothing, if no stop is in force, capital is fixed, the account's worth is not
        reliably known, or the new state cannot be written. Call it on the thread the
        strategy's callbacks run on."""
        return self._risk_control_coordinator.reset_peak(operator, reason)

    # ---- Convenience methods (for subclasses to use in calculate_signal) ----

    def get_effective_capital(self) -> Decimal:
        """
        Get current effective capital for position sizing.

        Returns:
            Available capital based on config (compound or fixed)
        """
        return self._get_effective_capital()

    # ---- Trade result tracking ----

    def on_order_filled(self, event: OrderFilled) -> None:
        """Handle order filled with top-level exception protection."""
        try:
            with self._checkpoint.event():
                self._trade_event_handler.handle_order_filled(event)
                _after_fill(self, event.instrument_id)
        except Exception as exc:  # noqa: BLE001 — engine doesn't guard callbacks; log and continue
            self.log.error(
                f"Exception in on_order_filled: {type(exc).__name__}: {exc}",
                color=LogColor.RED,
            )

    def on_order_accepted(self, event: OrderAccepted) -> None:
        """Handle an order the venue accepted, with top-level exception protection."""
        try:
            with self._checkpoint.event():
                ctx = self._get_context_from_instrument(event.instrument_id)
                if ctx is not None and _is_protective_order(ctx, event.client_order_id):
                    self._shutdown_repair.venue_accepted(event.instrument_id)
                    self._unprotected.wake(ctx)
                if self._mode.uses_strategy_stops and ctx is not None:
                    self._protective_stops.on_accepted(ctx, event.client_order_id)
        except Exception as exc:  # noqa: BLE001 — engine doesn't guard callbacks; log and continue
            self.log.error(
                f"Exception in on_order_accepted: {type(exc).__name__}: {exc}",
                color=LogColor.RED,
            )

    def on_order_updated(self, event: OrderUpdated) -> None:
        """Handle an order the venue modified, with top-level exception protection."""
        try:
            with self._checkpoint.event():
                ctx = self._get_context_from_instrument(event.instrument_id)
                if self._mode.uses_strategy_stops and ctx is not None:
                    self._protective_stops.on_updated(ctx, event)
                _wake_repair(self, event.instrument_id)
        except Exception as exc:  # noqa: BLE001 — engine doesn't guard callbacks; log and continue
            self.log.error(
                f"Exception in on_order_updated: {type(exc).__name__}: {exc}",
                color=LogColor.RED,
            )

    def on_order_expired(self, event: OrderExpired) -> None:
        """An order the venue let expire: a stop it was is no longer there."""
        try:
            with self._checkpoint.event():
                _enter_after_close(self, event.instrument_id)
                _wake_repair(self, event.instrument_id)
        except Exception as exc:  # noqa: BLE001 — engine doesn't guard callbacks; log and continue
            self.log.error(
                f"Exception in on_order_expired: error_type={type(exc).__name__}",
                color=LogColor.RED,
            )

    def on_position_closed(self, event: PositionClosed) -> None:
        """Handle position closed with top-level exception protection."""
        try:
            with self._checkpoint.event():
                self._trade_event_handler.handle_position_closed(event)
                _wake_repair(self, event.instrument_id)
        except Exception as exc:  # noqa: BLE001 — engine doesn't guard callbacks; log and continue
            self.log.error(
                f"Exception in on_position_closed: {type(exc).__name__}: {exc}",
                color=LogColor.RED,
            )

    def on_order_canceled(self, event: OrderCanceled) -> None:
        """Handle order canceled with top-level exception protection.

        The record still runs before the body -- a confirmation that goes missing
        reads exactly like a cancel that never landed, and a body that throws must
        not take it along. Inside the guard rather than ahead of it, though: the
        engine re-raises anything a callback lets escape, so a statement outside
        the try is one the strategy process can die on.
        """
        try:
            with self._checkpoint.event():
                record_cancel_confirmed(
                    self.log,
                    order_id=event.client_order_id,
                    instrument_id=event.instrument_id,
                )
                self._trade_event_handler.handle_order_canceled(event)
                _enter_after_close(self, event.instrument_id)
                _wake_repair(self, event.instrument_id)
        except Exception as exc:  # noqa: BLE001 — engine doesn't guard callbacks; log and continue
            self.log.error(
                f"Exception in on_order_canceled: {type(exc).__name__}: {exc}",
                color=LogColor.RED,
            )

    def on_order_rejected(self, event: OrderRejected) -> None:
        """Handle order rejected event (rejection-breaker body delegated to OrderReconciler).

        The engine dispatches this callback by name, so the thin shell must stay on the
        Strategy class; the shell keeps the top-level try/except guard (engine callback
        exceptions must not break through the strategy process) while the body lives in
        the component.
        """
        try:
            with self._checkpoint.event():
                self._reconciler.handle_order_rejected(event)
                _enter_after_close(self, event.instrument_id)
                _wake_repair(self, event.instrument_id)
        except Exception as exc:  # noqa: BLE001 — engine doesn't guard callbacks; log and continue
            self.log.error(f"on_order_rejected handler failed: {exc}")

    def on_order_denied(self, event: OrderDenied) -> None:
        """Handle an order denied before dispatch (body delegated to OrderReconciler).

        NautilusTrader swallows an exception raised in this callback without a word
        (measured on 2.0.0rc5 in a backtest), so the guard is here to leave the line behind, not to
        keep the engine running.
        """
        try:
            with self._checkpoint.event():
                self._reconciler.handle_order_denied(event)
                _enter_after_close(self, event.instrument_id)
                _wake_repair(self, event.instrument_id)
        except Exception as exc:  # noqa: BLE001 — engine doesn't guard callbacks; log and continue
            self.log.error(f"on_order_denied handler failed: {exc}")

    def on_order_cancel_rejected(self, event: OrderCancelRejected) -> None:
        """Handle order cancel rejected with top-level exception protection.

        Body delegated to OrderReconciler; the engine dispatches by name, so the thin
        shell stays on the Strategy class.

        The record runs before the body, for the same reason as ``on_order_canceled``
        -- and with more force here, since the body currently does nothing at all for a
        stop-loss, so without this line a refused stop-loss cancel leaves no trace
        whatsoever. It sits inside the guard for the same reason too.
        """
        try:
            with self._checkpoint.event():
                record_cancel_refused(
                    self.log,
                    order_id=event.client_order_id,
                    instrument_id=event.instrument_id,
                    reason=event.reason,
                )
                self._reconciler.handle_order_cancel_rejected(event)
                ctx = self._get_context_from_instrument(event.instrument_id)
                if ctx is not None:
                    self._spot_release.cancel_refused(ctx, event.client_order_id)
        except Exception as exc:  # noqa: BLE001 — engine doesn't guard callbacks; log and continue
            self.log.error(
                f"Exception in on_order_cancel_rejected: {type(exc).__name__}: {exc}",
                color=LogColor.RED,
            )

    # ---- Tick-level SL/TP monitoring ----

    def on_core_trade_tick(self, tick: TradeTick) -> None:
        self._execution_coordinator.handle_trade_tick(tick)

    def on_core_quote_tick(self, tick: QuoteTick) -> None:
        self._execution_coordinator.handle_quote_tick(tick)

    # ---- Historical data warmup ----

    def _get_warmup_config(self) -> WarmupConfig | None:
        """Get warmup config from strategy config."""
        # self.config.warmup is already a WarmupConfig object (built by base_config.py)
        return self.config.warmup

    def on_historical_data(self, data: object) -> None:
        """Handle historical bar data received from request_bars().

        NautilusTrader callback (dispatched by name); delegates to the coordinator.
        The engine does not guard callbacks, so a bare exception here would break
        through and kill the strategy process during warmup replay.
        """
        try:
            self._warmup_coordinator.handle_historical_data(data)
        except CheckpointValidationError as exc:
            # Replayed warmup state failed integrity checks. Stop in a controlled way
            # instead of crashing the engine — trading on a mismatched warmup state is
            # worse than not trading.
            self.log.error(
                f"[STARTUP] Historical warmup checkpoint validation failed; the strategy has "
                f"been stopped to avoid trading in a bad state: {exc}. Verify the snapshot / "
                f"historical data and restart.",
                color=LogColor.RED,
            )
            self.stop()
        except Exception as exc:  # noqa: BLE001 — engine doesn't guard callbacks; log and continue
            self.log.error(
                f"Exception in on_historical_data: {type(exc).__name__}: {exc}",
                color=LogColor.RED,
            )

    def on_historical_bars(self, bars: Sequence[Bar]) -> None:
        """Complete native bulk warmup after the engine updates registered indicators."""
        if not bars:
            return
        warmup = self._get_warmup_config()
        if warmup and warmup.checkpoints and warmup.checkpoints.points:
            self.log.error(
                "Historical bulk delivery cannot validate intermediate checkpoint values; "
                "refusing warmup instead of comparing them with final indicator values",
                color=LogColor.RED,
            )
            self.stop()
            return
        try:
            self._warmup_coordinator.maybe_mark_complete()
        except Exception as error:  # noqa: BLE001 - readiness failure stops strategy decisions
            self.log.error(
                f"Historical bulk warmup completion failed: {type(error).__name__}",
                color=LogColor.RED,
            )
            self.stop()

    def on_warmup_complete(self) -> None:
        """Hook: Called when historical data warmup is complete."""
        self.mark_ready()
        self.log.info(f"[READY] Strategy ready (file: {self._ready_file})")

    # ---- Multi-pair support methods ----

    def _derive_instrument_id_for_pair(self, pair: str) -> InstrumentId:
        """
        Derive instrument ID for a specific trading pair.

        Args:
            pair: Trading pair (e.g., "BTC-USDT")

        Returns:
            NautilusTrader InstrumentId
        """
        from custos_toolkit_nautilus.adapter.utils import instrument_id_str

        return InstrumentId.from_str(instrument_id_str(pair, self.config.trading.connector))

    def _derive_bar_type_for_instrument(self, instrument_id: InstrumentId) -> BarType:
        """Derive BarType directly from an InstrumentId.

        L1: reused when the caller already holds the instrument_id, avoiding a re-derive.
        """
        return derive_bar_type(self.config.platforms, instrument_id)

    def _derive_bar_type_for_pair(self, pair: str) -> BarType:
        """Derive BarType from a pair string via InstrumentId, then the instrument variant."""
        return self._derive_bar_type_for_instrument(self._derive_instrument_id_for_pair(pair))

    def _get_pair_from_instrument(self, instrument_id: InstrumentId) -> str | None:
        """Look up the pair string from an InstrumentId (O(1); _contexts keyed by InstrumentId)."""
        ctx = self._contexts.get(instrument_id)
        return ctx.pair if ctx else None

    def _get_context_from_instrument(self, instrument_id: InstrumentId) -> PairContext | None:
        """Get the context for an InstrumentId (O(1) dict.get)."""
        return self._contexts.get(instrument_id)

    def order_tracker_for(self, instrument_id: InstrumentId) -> OrderTracker | None:
        """Hand the base class's close paths this instrument's venue-refusal evidence.

        The evidence lives in the pair context's tracker, which the base class cannot
        reach on its own -- so without this override the containment flatten and
        ``emergency_close`` would keep using the reduce-only form on a venue that has
        already refused it.
        """
        ctx = self._contexts.get(instrument_id)
        return ctx.order_tracker if ctx is not None else None

    def spot_reserve_for(self, instrument_id: InstrumentId) -> Decimal | None:
        """Hand the base class's close paths the remainder this run must not sell.

        Recorded in the pair context at start; the containment flatten and
        ``emergency_close`` cannot reach it otherwise.
        """
        ctx = self._contexts.get(instrument_id)
        return ctx.spot_reserved_remainder if ctx is not None else None

    def _get_context(self, pair: str) -> PairContext | None:
        """Get the context for a pair string.

        _contexts is keyed by InstrumentId, so derive the InstrumentId first, then look it
        up -- consistent with ``PairContextCoordinator.create_context`` (which also uses
        ``_derive_instrument_id_for_pair``), so no separate pair->InstrumentId map is needed.
        """
        return self._contexts.get(self._derive_instrument_id_for_pair(pair))

    def _init_capital_allocator(self) -> None:
        """
        Initialize capital allocator if allocation config is present.

        Called during on_start() to set up multi-pair capital management.
        """
        if not self.config.trading.allocation:
            return

        initial_capital = self._get_effective_capital()

        self._capital_allocator = CapitalAllocator(
            config=self.config.trading.allocation,
            initial_capital=initial_capital,
            cache=self.cache,
        )

        # Register all pairs from the already-built contexts -- each ctx already carries
        # its derived instrument_id, so there's no need to re-derive from the config
        # string. contexts are inserted in config.trading.pairs order (dict preserves
        # order), so the registration order matches the original.
        for ctx in self._contexts.values():
            self._capital_allocator.register_pair(ctx.pair, ctx.instrument_id)

        self.log.info(
            f"CapitalAllocator initialized: pairs={len(self._contexts)}, "
            f"capital={initial_capital}, mode={self.config.trading.allocation.mode}"
        )
