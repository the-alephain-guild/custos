"""Shared in-memory strategy harness for the coordinator regression suite.

Built from the probes of the 2026-09-20 strategy-coordinator review so the
regressions exercise the real coordinators, trackers, price calculators and allocator. The
strategy environment, cache and order dispatch/report are controlled doubles; no
venue is contacted and no matching engine is imitated.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import MagicMock
from uuid import uuid4

from custos_toolkit.position.tracker import PositionTracker
from custos_toolkit.risk.orders import OrderPriceCalculator
from custos_toolkit_nautilus.adapter.config import TickMonitoringConfig
from custos_toolkit_nautilus.adapter.coordinators import (
    CheckpointKeeper,
    ExecutionCoordinator,
    PairContextCoordinator,
)
from custos_toolkit_nautilus.adapter.coordinators.shutdown_repair import ShutdownRepair
from custos_toolkit_nautilus.adapter.orders import (
    OrderTracker,
    StopLossSubmitter,
    TakeProfitSubmitter,
)
from custos_toolkit_nautilus.adapter.pair_context import TakeProfitState
from custos_toolkit_nautilus.adapter.protective_slots import ProtectiveSlots
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode
from custos_toolkit_nautilus.adapter.strategy_core import NautilusStrategyCore
from custos_toolkit_nautilus.adapter.tick_monitor import TickMonitorManager
from nautilus_trader.model import (
    Currency,
    CurrencyPair,
    InstrumentId,
    OrderSide,
    OrderType,
    Price,
    Quantity,
    StrategyId,
    Symbol,
)


def scaled_monitor(
    levels: int = 2, exit_pcts: tuple[str, ...] = (".5", ".5")
) -> TickMonitorManager:
    """A scaled take-profit monitor with ascending targets."""
    targets = [".02", ".04", ".06"]
    return TickMonitorManager(
        mode="tick",
        tp_method="scaled",
        tp_levels=[
            {"target_pct": Decimal(targets[i]), "exit_pct": Decimal(exit_pcts[i])}
            for i in range(levels)
        ],
    )


class Harness:
    """A strategy stand-in wired to the real coordinators under test."""

    def __init__(
        self,
        mode: SLTPMode = SLTPMode.TICK,
        monitor: TickMonitorManager | None = None,
    ) -> None:
        self.instrument = CurrencyPair(
            InstrumentId.from_str("BTC-USDT.OKX"),
            Symbol("BTC-USDT"),
            Currency.from_str("BTC"),
            Currency.from_str("USDT"),
            2,
            3,
            Price.from_str("0.01"),
            Quantity.from_str("0.001"),
            0,
            0,
        )
        self.position = NS(
            quantity=Decimal("1"),
            avg_px_open=Decimal("100"),
            is_long=True,
            is_short=False,
            is_closed=False,
            side="LONG",
            instrument_id=self.instrument.id,
            ts_opened=0,
            ts_last=0,
            strategy_id=StrategyId("Harness-000"),
        )
        self.positions = [self.position]
        self.orders: dict[str, NS] = {}
        self.sent: list[NS] = []
        self.cancelled: list[str] = []
        self.closed: list[tuple] = []
        self.now_ns = 100_000_000_000
        self.log = MagicMock()
        self.bars: list[NS] = [NS(close=Decimal("105"))]
        self.cache = NS(
            instrument=lambda _: self.instrument,
            positions_open=lambda instrument_id=None, **kw: self.of(instrument_id, self.positions),
            orders_open=lambda instrument_id=None, **kw: self.of(
                instrument_id, [o for o in self.orders.values() if o.is_open]
            ),
            # In flight to the venue or held by the emulator: none unless a test says so.
            orders_inflight=lambda **kw: [],
            orders_emulated=lambda **kw: [],
            order=lambda oid: self.orders.get(oid),
            # Newest first, the way the real cache stores them: NautilusTrader's
            # add_bar does push_front, and its own docs say "Index 0 is the most
            # recent". A single-bar double cannot catch a caller that reads the
            # wrong end, which is how LB-3 survived.
            bars=lambda _: list(self.bars),
            bar=lambda _: self.bars[0] if self.bars else None,
        )
        self.order_factory = NS(
            trader_id="CUSTOS-harness",
            generate_client_order_id=lambda: uuid4().hex,
            market=lambda **kw: self.order(OrderType.MARKET, **kw),
            stop_market=lambda **kw: self.order(OrderType.STOP_MARKET, **kw),
            limit=lambda **kw: self.order(OrderType.LIMIT, **kw),
        )
        self.alerts: dict[str, tuple[int, object]] = {}
        self.clock = NS(
            timestamp_ns=lambda: self.now_ns,
            timer_names=lambda: list(self.alerts),
            cancel_timer=lambda name: self.alerts.pop(name),
            set_time_alert_ns=self._set_alert,
        )
        self.strategy_id = StrategyId("Harness-000")
        self._mode = mode
        # What the runner's prepare_shutdown declared, if anything.
        self._shutdown_position_policy: str | None = None
        self.new_exposure_held = False
        self._ask_entry_admission = None
        self.entry_refusals = lambda: NautilusStrategyCore.entry_refusals(self)
        self._order_signal_map: dict[str, str] = {}
        self._capital_allocator = None
        self._risk_controller = MagicMock()
        self._risk_control_coordinator = MagicMock()
        self._risk_manager = MagicMock()
        self.config = NS(
            position=NS(limits=NS(max_total_positions=0), capital_mode="fixed_capital"),
            trading=NS(order_type="market", allow_reversal=True),
            risk=NS(
                trade=NS(
                    take_profit=NS(method="none", scaled=None),
                    stop_loss=NS(method="atr", close_if_passed=True),
                    max_loss_pct=0.05,
                    max_loss_pct_written=True,
                    unprotected_close_after=0,
                ),
                # tick() feeds trades, so the monitor is configured to read them.
                tick_monitoring=TickMonitoringConfig(enabled=True, tick_type="trade"),
            ),
        )
        self._get_tick_monitoring_config = lambda: self.config.risk.tick_monitoring
        tracker = PositionTracker()
        tracker.record_entry(Decimal("100"), Decimal("1"))
        self.ctx = NS(
            pair="BTC-USDT",
            instrument_id=self.instrument.id,
            bar_type="fixture",
            order_tracker=OrderTracker(),
            protective_slots=ProtectiveSlots(),
            position_tracker=tracker,
            tick_monitor=monitor,
            indicators={"atr": NS(initialized=True, value=Decimal("2"))},
            allocated_capital=Decimal("0"),
            active_signal_id=None,
            entry_after_close=None,
            spot_release=None,
            break_even_applied=False,
            break_even_due=False,
            unfollowed_fills=[],
            several_positions_said_ns=None,
            stale_cancel_attempts={},
            take_profit=TakeProfitState(),
            last_stop=None,
            unprotected=None,
            stop_sent_ns=0,
            exit_expected_until_ns=0,
            unowned_entry_order_ids=set(),
            exchange_sl_rebuild_deadline_ns=0,
            native_trailing_rebuild_deadline_ns=0,
            spot_reserved_remainder=None,
        )
        self.ctx.execution_manager = NS(create_entry_order=self.entry_order)
        self._contexts = {self.instrument.id: self.ctx}
        self._get_context_from_instrument = lambda _: self.ctx
        self._order_calculator = OrderPriceCalculator(
            {"stop_loss": {"method": "atr", "atr": {"multiplier": 2}}}
        )
        self.ctx.sl_submitter = StopLossSubmitter(
            self.order_factory, self.cache, self.log, self._order_calculator
        )
        self.ctx.tp_submitter = TakeProfitSubmitter(
            self.order_factory, self.cache, self.log, self._order_calculator
        )
        from custos_toolkit_nautilus.adapter.coordinators import (
            EarlierSpotStops,
            SignalExecutionCoordinator,
            SLTPCoordinator,
            SpotShorts,
            TakeProfitCoordinator,
            UnprotectedCoordinator,
        )

        self._sltp_coordinator = SLTPCoordinator(self)
        self._signal_execution_coordinator = SignalExecutionCoordinator(self)
        self._pair_context_coordinator = PairContextCoordinator(self)
        # Inactive until a test opens it on a directory: nothing is written.
        self._checkpoint = CheckpointKeeper(self)
        self.pause = MagicMock()
        self.lift_block = MagicMock()
        self.on_trade_closed = MagicMock()
        self._shutdown_repair = ShutdownRepair(self)
        self._take_profits = TakeProfitCoordinator(self)
        self._unprotected = UnprotectedCoordinator(self)
        self._spot_shorts = SpotShorts(self)
        self._earlier_spot_stops = EarlierSpotStops(self)
        self._spot_release = MagicMock()
        self._spot_release.begin.return_value = False
        self._spot_release.move_stop.return_value = False
        self._log_warning = self.log.warning
        self.order_tracker_for = lambda _: self.ctx.order_tracker
        self._close_order_built = lambda _order: None
        self._spot_exit_waits = lambda *_: False
        # The position began before any order a test builds (their ts_init is 0), so a
        # refusal of one of its closes is evidence about it.
        self.ctx.order_tracker.observe_position(self.position.ts_opened, -1)

    def rests_exchange_protection(self) -> bool:
        return self._mode is not SLTPMode.TICK

    def of(self, instrument_id: object, found: list[NS]) -> list[NS]:
        """Those of ``found`` that are ``instrument_id``'s. With one instrument traded
        everything is its own, whatever a test made of the instrument meanwhile."""
        if instrument_id is None or len(self._contexts) == 1:
            return found
        return [each for each in found if each.instrument_id == instrument_id]

    def order(self, kind, **kw) -> NS:
        oid = kw.get("client_order_id") or f"O-{len(self.orders) + 1}"
        order = NS(
            client_order_id=oid,
            strategy_id=self.strategy_id,
            instrument_id=kw.get("instrument_id", self.instrument.id),
            order_type=kind,
            quantity=kw["quantity"],
            side=kw["order_side"],
            is_reduce_only=kw.get("reduce_only", False),
            is_open=True,
            is_inflight=False,
            is_closed=False,
            is_pending_cancel=False,
            is_pending_update=False,
            is_quote_quantity=False,
            leaves_qty=kw["quantity"],
            filled_qty=Decimal("0"),
            ts_init=0,
            ts_last=0,
            trigger_price=kw.get("trigger_price"),
            price=kw.get("price"),
            tags=kw.get("tags"),
        )
        self.orders[oid] = order
        return order

    def entry_order(self, **kw) -> NS:
        return self.order(
            OrderType.LIMIT,
            instrument_id=kw["instrument_id"],
            order_side=OrderSide.BUY,
            quantity=self.instrument.make_qty(kw["size"] / Decimal(str(kw["bar"].close))),
            price=kw["bar"].close,
            reduce_only=False,
        )

    def _exit_order_built(self, order) -> None:
        self._checkpoint.exit_built(order)

    def submit_order(self, order) -> None:
        self.sent.append(order)

    def cancel_order(self, order, *_args) -> None:
        self.cancelled.append(order.client_order_id)

    def cancel_all_orders(self, *args) -> None:
        self.cancelled.extend(self.orders)

    def _close_position_with_fallback(self, position) -> None:
        NautilusStrategyCore._close_position_with_fallback(self, position)

    def close_position(self, *args, **kw) -> None:
        self.closed.append((args, kw))

    def tick(self, price: str) -> None:
        ExecutionCoordinator(self).handle_trade_tick(
            NS(instrument_id=self.instrument.id, price=Decimal(str(price)))
        )

    def _set_alert(self, name: str, at_ns: int, *, callback) -> None:
        assert name not in self.alerts, "a timer is cancelled before it is set again"
        assert at_ns > self.now_ns
        self.alerts[name] = (at_ns, callback)

    def advance(self, seconds: float) -> None:
        """Let time pass, firing what falls due on the way."""
        end_ns = self.now_ns + int(seconds * 1_000_000_000)
        while self.alerts:
            name, (at_ns, callback) = min(self.alerts.items(), key=lambda each: each[1][0])
            if at_ns > end_ns:
                break
            del self.alerts[name]
            self.now_ns = at_ns
            callback(None)
        self.now_ns = end_ns

    def flat(self) -> None:
        """Drop to a no-position, no-entry-history state."""
        self.positions = []
        self.ctx.position_tracker.reset()
