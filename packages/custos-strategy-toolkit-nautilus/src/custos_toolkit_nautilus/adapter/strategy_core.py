"""
Minimal strategy base class for NautilusTrader strategies.

Defines the minimal interface that all strategies must implement to work
with Runner (production/test) and Speculum (backtesting).

Inheritance hierarchy:
    nautilus_trader.Strategy
            │
            ▼
    NautilusStrategyCore  ← This class (minimal interface)
            │
       ┌────┴────┐
       ▼         ▼
    NautilusBaseStrategy    CustomStrategy
    (feature-rich)          (maximum flexibility)

Strategies that want full functionality (filters, risk management, position
management, etc.) should extend NautilusBaseStrategy.

Strategies that need maximum flexibility can extend NautilusStrategyCore
directly and implement all trading logic themselves.
"""

import logging
import os
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol, cast

from nautilus_trader.model import (
    Bar,
    ClientId,
    InstrumentId,
    OrderSide,
    QuoteTick,
    TimeInForce,
    TradeTick,
)
from nautilus_trader.trading import Strategy, StrategyConfig

from custos_toolkit_nautilus.adapter.cancel_audit import record_cancel_requested
from custos_toolkit_nautilus.adapter.state_persistence import (
    build_snapshot,
    decode_snapshot,
    encode_snapshot,
)

if TYPE_CHECKING:
    from custos_toolkit_nautilus.adapter.orders import OrderTracker
    from custos_toolkit_nautilus.adapter.runtime_types import (
        Cache,
        Instrument,
        Order,
        OrderFactory,
        Position,
    )

# Module-level logger, used as a fallback when self.log is unavailable.
_logger = logging.getLogger(__name__)


class _NautilusRuntimeSurface(Protocol):
    """Runtime methods omitted or narrowed by Nautilus Cython type metadata."""

    def subscribe_mark_prices(
        self,
        instrument_id: InstrumentId,
        client_id: object | None = None,
        params: dict[str, object] | None = None,
    ) -> None: ...

    def cancel_order(
        self,
        client_order_id: object,
        client_id: ClientId | None = None,
        params: dict[Any, Any] | None = None,
    ) -> None: ...

    def cancel_all_orders(
        self,
        instrument_id: InstrumentId,
        order_side: OrderSide | None = None,
        client_id: ClientId | None = None,
        strategy_only: bool = True,
        params: dict[Any, Any] | None = None,
    ) -> None: ...


class CloseAttempt(Enum):
    """Which form the next close of a position may take."""

    REDUCE_ONLY = "reduce_only"
    """The protective default: the venue rejects a duplicate rather than reversing."""

    PLAIN = "plain"
    """The escape hatch, earned by a refusal of the reduce-only form itself."""

    PLAIN_ALREADY_SPENT = "plain_already_spent"
    """The hatch was used for this position. What to do now is the caller's decision."""


def plan_close_attempt(
    *,
    reduce_only_refused: bool,
    plain_close_submitted: bool,
) -> CloseAttempt:
    """Decide which form a close of this position may take.

    ``reduce_only`` is the protective default and it is there for a reason: when a close
    is re-sent while the local cache still lags a fill that already closed the position,
    the venue rejects the duplicate instead of opening a reverse position. A plain order
    in that situation opens the reverse position. So the hatch needs two things.

    *Positive evidence.* ``reduce_only_refused`` means the venue named reduce-only as the
    problem -- not merely that something was rejected. The incident of 2026-07-31 is why
    that distinction is spelt out: arming keyed off the rejection classifier's ``logic``
    tier, which is documented as the bucket for *unrecognised* reasons, so a rejection
    carrying no reason at all armed the hatch while the venue was answering ``-1007``,
    execution status unknown -- the one context where a close may already have filled.

    *A single attempt.* The hatch is spent once used. Callers differ in what they do
    then, and the difference is deliberate: a per-bar path should send nothing, because
    re-sending on every bar is how a stale view turns into a position; a one-shot
    containment path should fall back to the reduce-only form, which may well be refused
    but cannot reverse anything, because attempting beats abstaining when the alternative
    is leaving exposure uncontained.
    """
    if not reduce_only_refused:
        return CloseAttempt.REDUCE_ONLY
    if plain_close_submitted:
        return CloseAttempt.PLAIN_ALREADY_SPENT
    return CloseAttempt.PLAIN


def read_cash_account(
    cache: "Cache", instrument_id: InstrumentId, warn: Callable[[str], None]
) -> bool | None:
    """Whether the account trading this instrument is a cash account.

    ``None`` when the account cannot be read, and that is said once per order so it
    can be counted. Callers then keep the protective form: the worst a refused
    reduce-only order can do is not close, while a plain order on a margin account
    whose cache lags a fill can open the reverse position.
    """
    try:
        account = cache.account_for_venue(instrument_id.venue)
    except Exception as exc:  # noqa: BLE001 - an unreadable account is an answer, not a crash
        reason = f"{type(exc).__name__}: {exc}"
    else:
        if account is not None:
            # By name, as the runner reads it: the enum compares equal to anything that
            # converts to its integer value.
            return str(account.account_type) == "CASH"
        reason = "no account in the cache"
    warn(
        f"order_form_account_unreadable instrument={instrument_id} reason={reason}; "
        "the order keeps reduce_only"
    )
    return None


def is_false_spot_short(cache: "Cache", position: "Position") -> bool:
    """Whether the engine shows ``position`` as a short on a cash account, which has none: it
    books the sale of coins it had no position for as one that opens a position, as after a
    start. An account that cannot be read makes none, since on a margin account a short is
    real."""
    if not position.is_short:
        return False
    return read_cash_account(cache, position.instrument_id, lambda _message: None) is True


@dataclass(frozen=True, slots=True)
class OrderForm:
    """How a close or a protective order goes out."""

    reduce_only: bool
    submitted: bool
    """The order is built here and passed to ``submit_order``.

    ``close_position`` cannot carry a plain close: the runner's safety gate refuses a
    plain ``close_position`` and recognises a plain close only as a submitted order
    whose quantity is within the position.
    """
    spends_hatch: bool
    """This is the position's one plain attempt, earned by a reduce-only refusal."""


def decide_order_form(*, cash_account: bool | None, attempt: CloseAttempt) -> OrderForm:
    """The one place that decides whether an order carries reduce_only.

    A cash account cannot sell what it does not hold, so the hazard reduce-only guards
    against -- a duplicate close opening the reverse position -- does not exist there,
    and spot adapters refuse the flag outright. Every close and protective order on a
    cash account therefore goes out plain. Anywhere else, including an account that
    could not be read, ``plan_close_attempt`` decides as before.
    """
    if cash_account is True:
        return OrderForm(reduce_only=False, submitted=True, spends_hatch=False)
    if attempt is CloseAttempt.PLAIN:
        return OrderForm(reduce_only=False, submitted=True, spends_hatch=True)
    return OrderForm(reduce_only=True, submitted=False, spends_hatch=False)


class ClosePlan(NamedTuple):
    """What a close of one position would be, and the evidence it was decided on."""

    tracker: "OrderTracker | None"
    cash_account: bool | None
    attempt: CloseAttempt
    form: OrderForm


def plan_close(strategy: Any, position: Any, *, warn: Callable[[str], None]) -> ClosePlan:
    """What ``strategy``'s close of ``position`` would be now, by the evidence it holds:
    the venue's refusals the instrument's tracker recorded (``order_tracker_for``) and the
    account. Reads only; ``warn`` is told what could not be read."""
    try:
        tracker = strategy.order_tracker_for(position.instrument_id)
    except Exception as exc:
        # No readable evidence is no evidence, and no evidence means the protective
        # form. This close runs on shutdown and containment paths that must not raise.
        warn(f"close fallback: could not read order state: error_type={type(exc).__name__}")
        tracker = None
    cash_account = read_cash_account(strategy.cache, position.instrument_id, warn)
    attempt = plan_close_attempt(
        reduce_only_refused=bool(tracker is not None and tracker.reduce_only_refused),
        plain_close_submitted=bool(tracker is not None and tracker.plain_close_submitted),
    )
    return ClosePlan(
        tracker,
        cash_account,
        attempt,
        decide_order_form(cash_account=cash_account, attempt=attempt),
    )


def read_order_form(
    cache: "Cache", instrument_id: InstrumentId, warn: Callable[[str], None]
) -> OrderForm:
    """The form of an order that never uses the escape hatch: protection and tick exits."""
    return decide_order_form(
        cash_account=read_cash_account(cache, instrument_id, warn),
        attempt=CloseAttempt.REDUCE_ONLY,
    )


def build_close_order(
    order_factory: "OrderFactory",
    instrument: "Instrument",
    position: "Position",
    form: OrderForm,
    quantity: Decimal,
) -> "Order":
    """A market IOC order that closes the position, for a form ``close_position``
    cannot carry (see ``OrderForm.submitted``).

    ``quantity`` is the position's on a margin account, and on a cash account what the
    account may sell of it (``spot_inventory.size_spot_exit``).
    """
    return order_factory.market(
        instrument_id=position.instrument_id,
        order_side=OrderSide.SELL if position.is_long else OrderSide.BUY,
        quantity=instrument.make_qty(quantity),
        time_in_force=TimeInForce.IOC,
        reduce_only=form.reduce_only,
    )


def order_only_reduces(order: "Order", *, cash_account: bool | None, strategy_id: object) -> bool:
    """Whether a working order can only take exposure away, by what the venue records.

    This is the evidence that survives a restart, when the order tracker is empty. On
    any account a reduce-only order says so itself. On a cash account a sell says so
    too -- it cannot sell what is not held -- but the venue streams are account-wide,
    so only this strategy's own sell is read that way: another strategy's sell is not
    this strategy's protection. Without a readable account only the flag counts.
    """
    if order.is_reduce_only:
        return True
    return (
        cash_account is True and order.side == OrderSide.SELL and order.strategy_id == strategy_id
    )


class BlockReason(Enum):
    """Why new risk is paused.

    ``MANUAL`` is an operator's ``pause()`` or a prepared shutdown. ``REJECTIONS`` is
    an instrument whose protective or closing orders the venue kept refusing.
    ``UNRECLAIMED`` is an instrument whose slot stops could not be taken back after a
    restart. ``QUARANTINED`` is an instrument whose slot state failed closed in the
    checkpoint; it is the one reason kept across a restart. ``PERSISTENCE_UNAVAILABLE``
    is a checkpoint that could not be written.
    """

    MANUAL = "manual"
    REJECTIONS = "rejections"
    UNRECLAIMED = "unreclaimed"
    QUARANTINED = "quarantined"
    PERSISTENCE_UNAVAILABLE = "persistence_unavailable"


# What ``resume()`` lifts: what lifted a pause before reasons were kept apart.
_RESUMABLE = frozenset({BlockReason.MANUAL, BlockReason.REJECTIONS, BlockReason.UNRECLAIMED})


class BlockReasons:
    """The reasons new risk is paused, each for an instrument or for the whole strategy.

    The strategy is paused while any reason is active. Lifting a reason lifts it only
    for the instrument it names, so one instrument's recovery does not lift another's.
    """

    def __init__(self) -> None:
        self._active: dict[tuple[BlockReason, str | None], str] = {}

    def add(
        self, reason: BlockReason, instrument_id: object | None = None, detail: str = ""
    ) -> None:
        key = (reason, None if instrument_id is None else str(instrument_id))
        self._active.setdefault(key, detail)

    def discard(self, reason: BlockReason, instrument_id: object | None = None) -> None:
        self._active.pop((reason, None if instrument_id is None else str(instrument_id)), None)

    def clear_resumable(self) -> None:
        """Lift what ``resume()`` lifts; a quarantine and an unwritable checkpoint stay."""
        for key in [k for k in self._active if k[0] in _RESUMABLE]:
            del self._active[key]

    def active(self) -> frozenset[tuple[BlockReason, str | None]]:
        return frozenset(self._active)

    def __bool__(self) -> bool:
        return bool(self._active)


def _instrument_for_record(cache: Any, order: Any, order_id: Any) -> Any:
    """The instrument a cancel record names, or None. Never raises: see cancel_audit."""
    instrument_id = getattr(order, "instrument_id", None)
    if instrument_id is not None:
        return instrument_id
    try:
        cached = cache.order(order_id)
    except Exception:  # noqa: BLE001 - a record must never cost a cancel
        return None
    return None if cached is None else cached.instrument_id


class NautilusStrategyCore(Strategy, ABC):
    """
    Abstract base class defining minimal strategy interface.

    All strategies (whether using NautilusBaseStrategy or custom implementation)
    must satisfy this interface for Runner and Speculum compatibility.

    Required methods (abstract):
        get_indicator_history(): Return indicator data for backtest visualization

    Optional methods (have default implementations):
        get_snapshot_state(): Return strategy state for persistence
        get_snapshot_indicators(): Return indicator state for persistence
        restore_from_snapshot(): Restore state from snapshot

    NautilusTrader lifecycle methods (inherited from Strategy):
        on_start(): Called when strategy starts
        on_stop(): Called when strategy stops
        on_bar(): Called on each bar event
        on_reset(): Called to reset strategy state

    Example (custom strategy without NautilusBaseStrategy):
        class MyCustomStrategy(NautilusStrategyCore):
            def __init__(self, config: MyCustomConfig):
                super().__init__(config)
                self.my_indicator = None

            def on_start(self) -> None:
                self.my_indicator = MyIndicator(period=20)
                self.register_indicator_for_bars(self.bar_type, self.my_indicator)

            def on_stop(self) -> None:
                pass

            def on_core_bar(self, bar: Bar) -> None:
                # Custom trading logic (Core template handles exceptions + pause)
                if self.my_indicator.value > threshold:
                    self.submit_order(...)

            def on_reset(self) -> None:
                if self.my_indicator:
                    self.my_indicator.reset()

            def get_indicator_history(self) -> dict:
                return {"my_indicator": {"points": [...]}}
    """

    # ---- Required extension methods ----

    @abstractmethod
    def get_indicator_history(self) -> dict[str, object]:
        """
        Return indicator history data for backtest visualization.

        This method is required for Speculum to visualize indicator data
        alongside price charts in backtest results.

        Returns:
            Dictionary mapping indicator names to their data.
            Format: {
                "indicator_name": {
                    "type": "INDICATOR_TYPE",
                    "config": {...},
                    "points": [
                        {"time": unix_timestamp, "value": float, ...},
                        ...
                    ]
                }
            }

        Example:
            return {
                "supertrend": {
                    "type": "SUPERTREND",
                    "config": {"atr_period": 10, "multiplier": 3.0},
                    "points": [
                        {"time": 1706745600, "value": 42150.5, "direction": 1},
                        {"time": 1706745660, "value": 42180.2, "direction": 1},
                    ]
                }
            }
        """
        ...

    # ---- Optional extension methods (with default implementations) ----

    def get_snapshot_state(self) -> dict[str, object]:
        """
        Return strategy-specific state for snapshot persistence.

        Override this method to include custom state that should be
        persisted and restored across strategy restarts.

        Returns:
            Dictionary of state to persist.

        Example:
            return {
                "prev_trend": self._prev_trend,
                "last_signal_time": self._last_signal_time,
            }
        """
        return {}

    def get_snapshot_indicators(self) -> dict[str, object]:
        """
        Return indicators for snapshot persistence.

        Override this method to include indicators that should be
        snapshotted. Indicators must support `to_snapshot()` method.

        Returns:
            Dictionary mapping indicator names to indicator objects.

        Example:
            return {
                "supertrend": self.supertrend,
                "atr": self.atr,
            }
        """
        return {}

    def restore_from_snapshot(self, snapshot: dict[str, object]) -> bool:
        """
        Restore strategy state from a snapshot.

        Override this method to restore custom state and indicators
        from a previously saved snapshot.

        Args:
            snapshot: Dictionary containing:
                - "state": Result of get_snapshot_state()
                - "indicators": Serialized indicator data

        Returns:
            True if restoration succeeded, False otherwise.

        Example:
            try:
                state = snapshot.get("state", {})
                self._prev_trend = state.get("prev_trend", 0)

                indicators = snapshot.get("indicators", {})
                if "supertrend" in indicators:
                    self.supertrend.from_snapshot(indicators["supertrend"])

                return True
            except Exception:
                # Restore failed: return False so the caller can fall back to a
                # cold start without snapshot state.
                return False
        """
        return True

    # ---- Sidecar control capabilities (pushed down to Core) ----

    _TEMPLATE_METHODS = frozenset({"on_bar", "on_trade", "on_quote"})

    def __init_subclass__(cls, **kw: object) -> None:
        super().__init_subclass__(**kw)
        for m in cls._TEMPLATE_METHODS:
            if m in cls.__dict__:
                raise TypeError(
                    f"{cls.__name__} must not override {m}; override on_core_{m[3:]} instead"
                )

    def __init__(self, config: StrategyConfig) -> None:
        super().__init__(config)
        self._block_reasons = BlockReasons()
        self._shutdown_position_policy: str | None = None
        self._new_exposure_held = False
        self._ask_entry_admission: Callable[[], tuple[str, ...]] | None = None
        self._ready: bool = False
        self._ready_file: str = os.environ.get("STRATEGY_READY_FILE", "/tmp/strategy_ready")

    # ---- Control: pause/resume/is_paused + ready ----

    @property
    def new_exposure_held(self) -> bool:
        """Whether the runner currently refuses every order that adds exposure."""
        return self._new_exposure_held

    def hold_new_exposure(self, held: bool) -> None:
        """The runner says whether it refuses what adds exposure, so that nothing which
        protects a position is withdrawn for an order that would not go out. This is not a
        pause: the strategy goes on deciding, and closes go out."""
        self._new_exposure_held = held

    def declare_entry_admission(self, ask: Callable[[], tuple[str, ...]]) -> None:
        """The runner hands over the question whether an order that adds exposure would go out
        now. ``ask`` answers with the reasons why not, and with none when it would. A runner
        that has the question declares it once, before the strategy starts."""
        if not callable(ask):
            raise TypeError(f"ask must be callable, got {type(ask).__name__}")
        self._ask_entry_admission = ask

    def entry_refusals(self) -> tuple[str, ...]:
        """Why an order that adds exposure would be refused just now; empty when none is known.

        Asked anew each time, and to be asked before anything that protects a position is
        withdrawn, or a position closed, for an entry that is to follow. Empty is no promise:
        what is about one order alone, such as its size, is judged when it is sent.

        - The runner never declared the question, as in a backtest or with one that does not
          have it: only ``hold_new_exposure`` counts.
        - It did, and there is no answer, or one that is no tuple of reasons: that is a refusal
          (``entry_admission_unreadable``). Closes, and stops for what is open, ask nothing."""
        held = ("new_exposure_held",) if self.new_exposure_held else ()
        if self._ask_entry_admission is None:
            return held
        try:
            answer: object = self._ask_entry_admission()
        except Exception as exc:  # noqa: BLE001 - no answer is an answer here, not a crash
            why = type(exc).__name__
        else:
            if isinstance(answer, tuple) and all(isinstance(reason, str) for reason in answer):
                return tuple(dict.fromkeys((*held, *answer)))
            why = f"answer of type {type(answer).__name__}"
        self._log_warning(f"entry_admission_unreadable: {why}; no entry goes out meanwhile")
        return (*held, "entry_admission_unreadable")

    @property
    def is_paused(self) -> bool:
        """Whether new risk is paused, for any reason."""
        return bool(self._block_reasons)

    @property
    def block_reasons(self) -> frozenset[tuple[BlockReason, str | None]]:
        """Why new risk is paused: each reason with its instrument, or None for all."""
        return self._block_reasons.active()

    def pause(
        self,
        reason: BlockReason = BlockReason.MANUAL,
        instrument_id: InstrumentId | None = None,
        detail: str = "",
    ) -> None:
        """Pause new risk. Without arguments this is an operator's pause."""
        self._block_reasons.add(reason, instrument_id, detail)

    def lift_block(self, reason: BlockReason, instrument_id: InstrumentId | None = None) -> None:
        """Lift one reason, for the instrument it was given for."""
        self._block_reasons.discard(reason, instrument_id)

    def resume(self) -> None:
        """Lift an operator's pause and the pauses after refused orders. A quarantined
        instrument and a checkpoint that cannot be written stay paused.

        These pauses leave the engine running, and it refuses to resume a strategy that
        runs, so its own transition is asked for only where there is one to make."""
        if self.is_stopped() or self.is_degraded():
            super().resume()
        self._lift_on_resume()

    def _lift_on_resume(self) -> None:
        self._block_reasons.clear_resumable()

    def prepare_shutdown(self, position_policy: str) -> None:
        """Freeze strategy decisions under the owner-declared shutdown policy."""

        if position_policy not in {"preserve", "flatten"}:
            raise ValueError("shutdown position policy must be preserve or flatten")
        self._shutdown_position_policy = position_policy
        self._block_reasons.add(BlockReason.MANUAL)

    def shutdown_incomplete(self) -> None:
        """The owner gave up on the ``flatten`` it had declared: time ran out, or it failed.

        The strategy goes on as one told to preserve its positions: it decides nothing and
        takes on no new risk, and what protects a position is no longer in a close's way.
        Another ``prepare_shutdown`` may follow. Without a flatten under way this changes
        nothing."""
        if self._shutdown_position_policy == "flatten":
            self.prepare_shutdown("preserve")

    def is_ready(self) -> bool:
        return self._ready

    def mark_ready(self) -> None:
        if self._ready:
            return
        try:
            Path(self._ready_file).touch()
            self._ready = True
        except OSError as exc:
            self._log_warning(f"mark_ready: failed to touch ready file: {exc}")

    _BASE_COMMANDS = frozenset({"pause", "resume", "shutdown", "emergency_close"})

    def supported_commands(self) -> frozenset[str]:
        return self._BASE_COMMANDS

    # ---- Template methods: top-level exception guard + pause short-circuit ----
    # The engine does not guard strategy callbacks: a single-event error must be
    # caught here so it never kills the strategy process (only the current event
    # is skipped). on_core_* hold the real per-strategy logic.

    # Engine callbacks: NautilusTrader does NOT shield strategy callbacks from
    # exceptions — an uncaught error here exits the strategy process and can strand
    # an open position. The three callbacks below swallow, log, and skip the current
    # bar/tick so the engine keeps delivering the next one. A subclass that keeps a
    # checkpoint commits a bar's hygiene and its decision as two events.
    def on_bar(self, bar: Bar) -> None:
        try:
            if self._shutdown_position_policy is not None:
                self._on_bar_in_shutdown(bar)
                return
            self._on_bar_risk_hygiene(bar)
            if self._block_reasons:
                return
            self.on_core_bar(bar)
        except Exception as exc:
            self._log_error(f"on_bar: {type(exc).__name__}: {exc}")

    # The tick callbacks are gated on shutdown, not on the soft pause. A pause
    # stops taking on new risk -- the bar path, above -- while the tick path only
    # ever closes: trailing exits, tick stops, scaled take-profit. Holding it
    # during a pause left a position that could no longer be exited by the very
    # mechanism meant to protect it, and a repaired stop did not lift the pause.
    # Shutdown is a different scope and still stops everything.
    def on_trade(self, tick: TradeTick) -> None:
        try:
            if self._shutdown_position_policy is not None:
                return
            self.on_core_trade_tick(tick)
        except Exception as exc:
            self._log_error(f"on_trade: {type(exc).__name__}: {exc}")

    def on_quote(self, tick: QuoteTick) -> None:
        try:
            if self._shutdown_position_policy is not None:
                return
            self.on_core_quote_tick(tick)
        except Exception as exc:
            self._log_error(f"on_quote: {type(exc).__name__}: {exc}")

    def on_core_bar(self, bar: Bar) -> None: ...

    def on_core_trade_tick(self, tick: TradeTick) -> None: ...

    def on_core_quote_tick(self, tick: QuoteTick) -> None: ...

    def _on_bar_risk_hygiene(self, bar: Bar) -> None: ...

    def _on_bar_in_shutdown(self, bar: Bar) -> None:
        """A bar after ``prepare_shutdown``: no decision is taken on it."""

    # ---- Framework state persistence (native on_save/on_load) ----

    def on_save(self) -> dict[str, bytes]:
        """Framework lifecycle hook: persist strategy global state.

        Core strategies have no per-pair contexts, so only the
        ``get_snapshot_state()`` global state is persisted. NautilusTradingStrategy
        overrides this with a per-pair version. The framework calls ``save()`` at
        stop/dispose when save_state=True and a cache database is configured.
        Best-effort: failures are logged, never raised.
        """
        try:
            ts = self.clock.timestamp_ns() if self.clock else 0
            snapshot = build_snapshot({}, self.get_snapshot_state(), self.__class__.__name__, ts)
            return encode_snapshot(snapshot)
        except Exception as exc:
            self._log_warning(f"on_save failed: {exc}")
            return {}

    def on_load(self, state: dict[str, bytes]) -> None:
        """Framework lifecycle hook: restore strategy global state.

        A Core subclass's ``restore_from_snapshot`` only restores scalar state
        (not indicators), so it is safe to restore directly in on_load (kernel
        build, before on_start). Best-effort.
        """
        try:
            snapshot = decode_snapshot(state)
            if snapshot is None:
                return
            global_state = snapshot.get("global_state", {})
            if global_state:
                self.restore_from_snapshot({"state": global_state})
        except Exception as exc:
            self._log_warning(f"on_load failed: {exc}")

    # ---- Cancelling: recorded on the way out, so the outcome can be counted ----

    def subscribe_mark_prices(
        self,
        instrument_id: InstrumentId,
        client_id: object | None = None,
        params: dict[str, object] | None = None,
    ) -> None:
        """Expose the inherited Actor subscription through the typed strategy surface."""
        cast(_NautilusRuntimeSurface, super()).subscribe_mark_prices(
            instrument_id,
            client_id=client_id,
            params=params,
        )

    def cancel_order(self, order: Any, client_id: Any = None, params: Any = None) -> None:
        """Cancel one order, recording that the venue was asked.

        The override sits on the base class on purpose. Cancels are issued from eight
        places today -- shutdown, reversal, the orphan sweep, the SL/TP paths -- and a
        record that each of them has to remember to write is a record that the ninth
        will not have. Here there is nothing to route around, and a cancel site added
        later is covered without anyone thinking about it.

        ``order`` is an order or its ``ClientOrderId``: the toolkit passes orders, the
        runner passes ids, which is what NautilusTrader 2.0's own ``cancel_order`` takes.
        For an id the instrument comes from the cache's copy of the order.
        """
        order_id = getattr(order, "client_order_id", order)
        record_cancel_requested(
            self.log,
            order_id=order_id,
            instrument_id=_instrument_for_record(self.cache, order, order_id),
        )
        self._venue_cancel_order(order, client_id, params)

    def cancel_all_orders(
        self,
        instrument_id: InstrumentId,
        order_side: OrderSide | None = None,
        client_id: ClientId | None = None,
        strategy_only: bool = True,
        params: dict[Any, Any] | None = None,
    ) -> None:
        """Cancel this instrument's open orders, recording one line per order.

        The bulk call names an instrument, not orders, so on its own it says nothing
        about how many cancels were asked for -- and that count is exactly the left-hand
        side of the question the cancel records exist to answer. So the open orders are
        enumerated first and each one recorded.

        The enumeration is best-effort: if the cache cannot be read, the cancel still
        goes out unrecorded. Losing a record is bad; losing a cancel is worse.
        """

        if order_side is None:
            order_side = OrderSide.NO_ORDER_SIDE
        try:
            for order in self.cache.orders_open(instrument_id=instrument_id):
                if order_side != OrderSide.NO_ORDER_SIDE and order.side != order_side:
                    # Recording orders the venue was never asked about would inflate the
                    # left-hand side of the count and make a healthy run look lossy.
                    continue
                record_cancel_requested(
                    self.log,
                    order_id=getattr(order, "client_order_id", None),
                    instrument_id=instrument_id,
                )
        except Exception as exc:  # noqa: BLE001 — see docstring: the cancel outranks the record
            self._log_warning(f"cancel_all_orders: could not enumerate open orders: {exc}")

        self._venue_cancel_all_orders(
            instrument_id,
            order_side,
            client_id,
            strategy_only,
            params,
        )

    # The handoff to the framework's own implementations, named so that the recording
    # above can be exercised without a running engine -- the Cython base needs one.
    def _venue_cancel_order(self, order: Any, client_id: Any, params: Any) -> None:
        # 2.0 takes the ClientOrderId, not the order object used by our compatibility
        # surface. Preserve the optional client and params arguments when delegating.
        client_order_id = getattr(order, "client_order_id", order)
        cast(_NautilusRuntimeSurface, super()).cancel_order(
            client_order_id,
            client_id=client_id,
            params=params,
        )

    def _venue_cancel_all_orders(
        self,
        instrument_id: InstrumentId,
        order_side: OrderSide | None,
        client_id: ClientId | None,
        strategy_only: bool,
        params: dict[Any, Any] | None,
    ) -> None:
        cast(_NautilusRuntimeSurface, super()).cancel_all_orders(
            instrument_id,
            order_side=order_side,
            client_id=client_id,
            strategy_only=strategy_only,
            params=params,
        )

    # ---- Closing a position when the venue refuses the protective form ----

    def order_tracker_for(self, instrument_id: Any) -> "OrderTracker | None":
        """The tracker holding this instrument's venue-refusal evidence, if any.

        Core keeps no per-instrument order state, so it has no evidence and the close
        paths below take the protective default. Subclasses that do keep it -- such as
        ``NautilusTradingStrategy``, whose pair contexts each own an ``OrderTracker`` --
        override this so the close paths can see what the venue has already refused.
        """
        return None

    def spot_reserve_for(self, instrument_id: Any) -> Decimal | None:
        """The base this run must not sell on a cash account, recorded when it started.

        Core keeps no per-instrument state, so it reserves nothing; subclasses that
        record the starting remainder in their pair contexts override this.
        """
        return None

    def close_all_positions_with_fallback(self, instrument_id: Any) -> None:
        """Close this instrument's open positions, dropping reduce-only only on evidence.

        The containment entry point: the runner's breaker calls this when it needs
        exposure gone. It is the same decision the regular exit path makes, because a
        venue that refuses the reduce-only form refuses it for every path, and the
        breaker's flatten is the moment that most needs a close to land.

        One thing it cannot do, said plainly so the record does not read otherwise: a
        rejection reaches the strategy asynchronously as an event, while this is a single
        synchronous pass. A refusal that happens *during* this call is not visible to it.
        This helps when the refusal was already recorded, which is the shape the real
        incident had.
        """
        for position in self.cache.positions_open(instrument_id=instrument_id):
            self._close_position_with_fallback(position)

    def close_position(self, position: Any, *args: Any, **kwargs: Any) -> None:
        """Close one position; not a short on a cash account (``is_false_spot_short``)."""
        if is_false_spot_short(self.cache, position):
            self._leaves_false_spot_short(position)
        else:
            super().close_position(position, *args, **kwargs)

    def close_all_positions(self, instrument_id: InstrumentId, *args: Any, **kwargs: Any) -> None:
        """Close every position of the instrument; nothing where one is a short on a cash
        account (``is_false_spot_short``)."""
        for position in self.cache.positions_open(instrument_id=instrument_id):
            if is_false_spot_short(self.cache, position):
                self._leaves_false_spot_short(position)
                return
        super().close_all_positions(instrument_id, *args, **kwargs)

    def _leaves_false_spot_short(self, position: "Position") -> None:
        """Whoever asked for a close would have bought. The coins are sold and nothing is owed,
        so there is nothing to close."""
        self._log_error(
            f"[{position.instrument_id}] false_spot_short_not_closed quantity="
            f"{position.quantity}: a cash account has no short, and closing it would buy. Look "
            "at the account for coins that are left"
        )

    def rests_exchange_protection(self) -> bool:
        """Whether every position this strategy opens is protected by a stop resting at the
        venue, which a runner may then wait for before it says the strategy stopped.

        Core places no protection of its own, so it promises none."""
        return False

    def plans_plain_close(self, instrument_id: Any) -> bool:
        """Whether ``close_all_positions_with_fallback(instrument_id)``, asked now, would
        send a close without reduce_only: on a cash account, or as the one plain attempt a
        refusal of the reduce-only form earned. It is decided as that close decides, and
        nothing is changed by asking. With no open position nothing would be sent."""
        return any(
            not plan_close(self, position, warn=lambda _message: None).form.reduce_only
            for position in self.cache.positions_open(instrument_id=instrument_id)
        )

    def _close_position_with_fallback(self, position: Any) -> None:
        """Submit one close, in the strongest form the evidence allows."""
        if is_false_spot_short(self.cache, position):
            self._leaves_false_spot_short(position)
            return
        tracker, cash_account, attempt, form = plan_close(self, position, warn=self._log_warning)
        if form.spends_hatch:
            self._log_warning(
                f"Closing {position.instrument_id} without reduce_only: the venue refused "
                f"the reduce-only form for this position. This is the one plain attempt"
            )
        elif attempt is CloseAttempt.PLAIN_ALREADY_SPENT and form.reduce_only:
            self._log_warning(
                f"Closing {position.instrument_id} with reduce_only although the venue "
                f"refused it: the one plain attempt is spent. This will likely be refused "
                f"too, but a refused reduce-only order cannot open a reverse position"
            )

        if not form.submitted:
            self.close_position(
                position,
                reduce_only=form.reduce_only,
                time_in_force=TimeInForce.IOC,
            )
            return

        instrument = self.cache.instrument(position.instrument_id)
        if instrument is None:
            self._log_warning(f"close fallback: instrument {position.instrument_id} not found")
            return
        quantity = Decimal(str(position.quantity))
        if cash_account:
            if self._spot_exit_waits(position, quantity):
                return
            # spot_inventory reads the account through this module's read_cash_account.
            from custos_toolkit_nautilus.adapter.spot_inventory import size_spot_exit

            try:
                reserved = self.spot_reserve_for(position.instrument_id)
            except Exception as exc:
                self._log_warning(f"close fallback: could not read the spot reserve: {exc}")
                reserved = None
            sized = size_spot_exit(self.cache, position.instrument_id, quantity, reserved, None)
            sized.announce(
                str(position.instrument_id), warning=self._log_warning, info=self._log_warning
            )
            if sized.refused:
                return
            quantity = sized.quantity
        order = build_close_order(self.order_factory, instrument, position, form, quantity)
        self._close_order_built(order)
        if tracker is not None:
            tracker.add_close_order(order.client_order_id)
        if cast(bool | None, self.submit_order(order)) is False:
            if tracker is not None:
                tracker.remove_order(order.client_order_id)
            self._log_warning(
                f"close fallback: the close of {position.instrument_id} was refused "
                "locally before dispatch"
            )
            return
        if form.spends_hatch and tracker is not None:
            tracker.mark_plain_close_submitted()

    def _spot_exit_waits(self, position: "Position", quantity: Decimal) -> bool:
        """Whether this close of a cash account's position has to wait because own orders
        hold the coins. A subclass that says so takes them down and closes again."""
        return False

    def _close_order_built(self, order: "Order") -> None:
        """``order`` closes a position and is submitted next. A subclass that refuses
        orders at ``submit_order`` lets this one pass by it."""

    def _exit_order_built(self, order: "Order") -> None:
        """``order`` does what an exit signal asks and is submitted next. A subclass whose
        position may be gone by the time the order is sent on measures it then."""

    # ---- Emergency close (Crucible graceful-close layer) ----

    def emergency_close(self) -> None:
        """Best-effort close of all open positions on Crucible emergency.

        Market IOC. Iterate ``cache.positions_open()``; for each position first
        ``cancel_all_orders`` (so resting reduce_only orders do not consume
        capacity and cause -2022 rejection), then close it through
        ``_close_position_with_fallback`` -- reduce-only unless the venue has
        already refused that form for the position, in which case the one plain
        attempt applies. See ``plan_close_attempt``.

        best-effort + fail-safe: one position's failure does not abort the rest,
        and this method **never propagates**. docker stop is the hard fallback
        layer; closing is only the best-effort layer in front of it and must
        never delay or block shutdown on close failure. Acquiring
        ``positions_open()`` is itself within the fail-safe scope (a throw on the
        first resource-acquisition line must not escape either). One-shot: no
        retry, no tight loop.

        Subclasses such as NautilusTradingStrategy may override for finer-grained
        serialized cancel/replace.
        """
        try:
            # Materialize inside the try: if positions_open() returns a lazy
            # iterable, an iteration error is also covered by fail-safe and will
            # not escape the method.
            positions = list(self.cache.positions_open())
        except Exception as exc:
            self._log_warning(f"emergency_close: failed to read open positions: {exc}")
            return

        for pos in positions:
            self._emergency_close_position(pos)

    def _emergency_close_position(self, position: "Position") -> None:
        """Cancel ``position``'s instrument's orders, then close it. Never propagates."""
        try:
            if is_false_spot_short(self.cache, position):
                self._leaves_false_spot_short(position)
                return  # what rests there covers coins
        except Exception as exc:
            self._log_warning(f"emergency_close {position.instrument_id} not judged: {exc}")
        # Cancel and close use separate try blocks: cancel is a best-effort
        # step to lower -2022 risk; if it fails we must still attempt the
        # close and never skip it.
        try:
            self.cancel_all_orders(position.instrument_id)
        except Exception as exc:
            self._log_warning(f"emergency_close cancel {position.instrument_id} failed: {exc}")
        try:
            self._close_position_with_fallback(position)
        except Exception as exc:
            self._log_warning(f"emergency_close {position.instrument_id} failed: {exc}")

    # ---- Logging helpers (self.log may be unavailable in tests) ----

    def _log_warning(self, msg: str) -> None:
        log = getattr(self, "log", None)
        if log is not None and hasattr(log, "warning"):
            try:
                log.warning(msg)
                return
            except Exception:
                # Framework log raised: fall through to the module logger below.
                pass
        _logger.warning(msg)

    def _log_error(self, msg: str) -> None:
        log = getattr(self, "log", None)
        if log is not None and hasattr(log, "error"):
            try:
                log.error(msg)
                return
            except Exception:
                # Framework log raised: fall through to the module logger below.
                pass
        _logger.error(msg)
