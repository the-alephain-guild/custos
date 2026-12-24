"""What can go wrong between taking a stop down and selling the coins it held.

The real coordinator on the in-memory harness: the test decides when the venue answers, when
the account shows the coins, and what the runner says. The position is one coin at 100, its
stop at 90. ``test_spot_release_on_engine`` runs the same on the simulated exchange.
"""

from __future__ import annotations

from contextlib import nullcontext
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit.signals.types import Signal, SignalDirection  # noqa: E402
from custos_toolkit_nautilus.adapter.coordinators import (  # noqa: E402
    OrderReconciler,
    SignalExecutionCoordinator,
    TradeEventHandler,
)
from custos_toolkit_nautilus.adapter.coordinators.spot_release import (  # noqa: E402
    BALANCE_WAIT_NS,
    SpotReleaseCoordinator,
    timer_name,
)
from custos_toolkit_nautilus.adapter.execution import ExecutionManager  # noqa: E402
from custos_toolkit_nautilus.adapter.scaled_exit_ladder import (  # noqa: E402
    TakeProfitLevelState,
)
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode  # noqa: E402
from custos_toolkit_nautilus.adapter.tick_monitor import TickMonitorManager  # noqa: E402
from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy  # noqa: E402
from nautilus_trader.model import (  # noqa: E402
    AccountType,
    Money,
    OrderType,
    Price,
    Quantity,
)

from tests.toolkit._strategy_harness import Harness, scaled_monitor  # noqa: E402

_SEC = 1_000_000_000
_MS = 1_000_000
_BAR = NS(close=Price.from_str("105.00"), ts_event=0)


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000 * _SEC
        self.timers: dict[str, tuple[int, object]] = {}

    def timestamp_ns(self) -> int:
        return self.now

    def timer_names(self) -> list[str]:
        return list(self.timers)

    def cancel_timer(self, name: str) -> None:
        del self.timers[name]

    def set_time_alert_ns(self, name: str, at_ns: int, *, callback) -> None:
        self.timers[name] = (at_ns, callback)

    def pass_time(self, ns: int) -> None:
        until = self.now + ns
        while due := [(at, name) for name, (at, _) in self.timers.items() if at <= until]:
            at, name = min(due)
            self.now, callback = at, self.timers.pop(name)[1]
            callback(None)
        self.now = until


class _Spot:
    def __init__(self, mode: SLTPMode = SLTPMode.HYBRID, monitor=None, *, fee: str = "0") -> None:
        self.h = h = Harness(mode=mode, monitor=monitor)
        self.clock = h.clock = _Clock()
        self.total = Decimal(1) - Decimal(fee)
        # None: what the resting sales leave; else what the account says whatever rests.
        self.says_free: Decimal | None = None
        h.cache.account_for_venue = lambda _venue: NS(
            account_type=AccountType.CASH,
            balance_free=lambda c: Money(self._free(), c),
            balance_total=lambda c: Money(self.total, c),
        )
        self.last = Decimal(105)
        h.cache.price = lambda _instrument, _kind: self.last
        h.ctx.execution_manager = ExecutionManager(h.order_factory, h.cache, h.log)
        h.cancel_order = self._cancel
        h._close_position_with_fallback = MagicMock()
        h._entry_gates_pass = MagicMock(return_value=True)
        self.release = h._spot_release = SpotReleaseCoordinator(h)
        self.signals = h._signal_execution_coordinator = SignalExecutionCoordinator(h)
        self.stop = self._stop("90", "1")

    def _stop(self, price: str, quantity: str) -> NS:
        order = self.h.order(
            OrderType.STOP_MARKET,
            order_side=self.h.instrument and _sell(),
            quantity=Quantity.from_str(quantity),
            trigger_price=Price.from_str(price + ".00"),
        )
        self.h.ctx.order_tracker.add_exchange_sl_order(order.client_order_id, Decimal(quantity))
        return order

    def _free(self) -> Decimal:
        if self.says_free is not None:
            return self.says_free
        locked = sum(
            Decimal(str(o.leaves_qty))
            for o in self.h.orders.values()
            if o.is_open and o.order_type is OrderType.STOP_MARKET
        )
        return max(self.total - locked, Decimal(0))

    def _cancel(self, order, *_args) -> None:
        self.h.cancelled.append(order.client_order_id)
        order.is_pending_cancel = True

    # ---- what the venue answers
    def _over(self, order: NS) -> None:
        order.is_open, order.is_closed, order.is_pending_cancel = False, True, False

    def told(self) -> None:
        self.release.advance(self.h.ctx)
        self.clock.pass_time(_MS)

    def cancelled(self, order: NS) -> None:
        self._over(order)
        self.told()

    def cancel_refused(self, order: NS) -> None:
        order.is_pending_cancel = False
        self.release.cancel_refused(self.h.ctx, order.client_order_id)
        self.clock.pass_time(_MS)

    def filled(self, order: NS, quantity: str | None = None) -> None:
        taken = Decimal(str(order.quantity)) if quantity is None else Decimal(quantity)
        self._over(order)
        self.total -= taken
        self.h.position.quantity -= taken
        if self.h.position.quantity <= 0:
            self.h.positions = []
        self.told()

    # ---- what the strategy does
    def exit(self, amount: str | None = None) -> None:
        signal = Signal(
            direction=SignalDirection.EXIT_LONG,
            price=Decimal(105),
            pair="BTC-USDT",
            amount=None if amount is None else Decimal(amount),
        )
        self.signals.execute_exit_for_pair(self.h.ctx, signal, _BAR)

    @property
    def sales(self) -> list[Decimal]:
        return [Decimal(str(o.quantity)) for o in self.h.sent if o.order_type is OrderType.MARKET]

    @property
    def stops(self) -> list[tuple[Decimal, Decimal]]:
        return [
            (Decimal(str(o.trigger_price)), Decimal(str(o.quantity)))
            for o in self.h.sent
            if o.order_type is OrderType.STOP_MARKET
        ]

    @property
    def over(self) -> bool:
        return self.h.ctx.spot_release is None and not self.clock.timers


def _sell():
    from nautilus_trader.model import OrderSide

    return OrderSide.SELL


_ONE, _NINETY = Decimal(1), Decimal(90)


# ---- waiting ---------------------------------------------------------------------------------


def test_nothing_is_sold_before_the_cancel_is_answered() -> None:
    v = _Spot()
    v.exit()
    assert v.h.cancelled == [v.stop.client_order_id]
    v.says_free = _ONE  # what the account says is not enough: the stop may still fill
    v.clock.pass_time(60 * _SEC)
    assert v.sales == []
    v.cancelled(v.stop)
    assert v.sales == [_ONE]


def test_the_sale_waits_for_the_account_to_show_the_coins() -> None:
    v = _Spot()
    v.exit()
    v.says_free = Decimal(0)
    v.cancelled(v.stop)
    v.clock.pass_time(2 * _SEC)
    assert v.sales == []
    v.says_free = None
    v.clock.pass_time(_SEC)
    assert v.sales == [_ONE]


def test_an_account_that_never_shows_them_gets_its_stop_back() -> None:
    v = _Spot()
    v.exit()
    v.says_free = Decimal("0.4")
    v.cancelled(v.stop)
    v.clock.pass_time(BALANCE_WAIT_NS)
    assert v.sales == [Decimal("0.4")], "what may be sold is"
    v.says_free = None
    v.filled(v.h.sent[-1])
    assert v.stops == [(_NINETY, Decimal("0.6"))]
    assert v.over


def test_a_fee_taken_in_the_coin_costs_no_wait() -> None:
    """The account never holds the whole position: what it holds in all is what is waited for."""
    v = _Spot(fee="0.002")
    v.exit()
    v.cancelled(v.stop)
    assert v.sales == [Decimal("0.998")]


def test_nothing_is_sent_from_within_the_event_itself() -> None:
    """The runner's order gate hears of the cancel after the strategy does."""
    v = _Spot()
    v.exit()
    v._over(v.stop)
    v.release.advance(v.h.ctx)
    assert v.sales == []
    v.clock.pass_time(_MS)
    assert v.sales == [_ONE]


# ---- what ends it without a sale --------------------------------------------------------------


def test_a_refused_cancel_sells_nothing_and_puts_back_what_was_cancelled() -> None:
    v = _Spot()
    v.stop.quantity = v.stop.leaves_qty = Quantity.from_str("0.6")
    other = v._stop("92", "0.4")
    v.exit()
    v.cancelled(other)
    assert not v.over
    v.cancel_refused(v.stop)
    assert v.sales == []
    assert v.stops == [(Decimal(92), Decimal("0.4"))]
    assert v.over


def test_a_cancel_the_runner_swallowed_counts_as_refused_after_a_while() -> None:
    v = _Spot()
    v.h.cancel_order = lambda *_: None
    v.exit()
    v.clock.pass_time(4 * _SEC)
    assert not v.over
    v.clock.pass_time(_SEC + _MS)
    assert (v.sales, v.stops, v.over) == ([], [], True)


def test_a_stop_that_fills_while_it_is_cancelled_ends_it() -> None:
    v = _Spot()
    v.exit()
    v.filled(v.stop)
    assert (v.sales, v.stops, v.over) == ([], [], True)


@pytest.mark.parametrize("answer", ["refused here", "rejected", "expired in part"])
def test_after_a_sale_that_leaves_something_the_stop_is_back_at_its_price(answer) -> None:
    v = _Spot()
    if answer == "refused here":
        v.h.submit_order = lambda order: (
            False if order.order_type is OrderType.MARKET else v.h.sent.append(order)
        )
    v.exit()
    v.cancelled(v.stop)
    if answer == "rejected":
        v.cancelled(v.h.sent[-1])
    if answer == "expired in part":
        v.filled(v.h.sent[-1], "0.7")
    left = Decimal("0.3") if answer == "expired in part" else _ONE
    assert v.stops == [(_NINETY, left)]
    assert v.h.ctx.order_tracker.exchange_sl_order_ids[-1] == v.h.sent[-1].client_order_id
    assert v.over


def test_a_sale_the_runner_never_sends_on_is_given_up() -> None:
    """Its order gate may take an order and send it later; the cache does not know it yet."""
    v = _Spot()

    def take(order) -> None:
        v.h.sent.append(order)
        if order.order_type is OrderType.MARKET:
            del v.h.orders[order.client_order_id]

    v.h.submit_order = take
    v.exit()
    v.cancelled(v.stop)
    assert v.sales == [_ONE]
    v.clock.pass_time(4 * _SEC)
    assert v.stops == []
    v.clock.pass_time(2 * _SEC)
    assert v.stops == [(_NINETY, _ONE)]


def test_the_stop_waits_for_its_coins_too() -> None:
    v = _Spot()
    v.exit("52.5")
    v.cancelled(v.stop)
    v.says_free = Decimal(0)
    v.filled(v.h.sent[-1])
    assert v.stops == []
    v.says_free = None
    v.clock.pass_time(_SEC)
    assert v.stops == [(_NINETY, Decimal("0.5"))]


@pytest.mark.parametrize("last", ["90", "89.99"])
def test_a_price_beyond_the_stop_sells_the_rest_once(last) -> None:
    v = _Spot()
    v.exit("52.5")
    v.cancelled(v.stop)
    v.last = Decimal(last)
    v.filled(v.h.sent[-1])
    v.h._close_position_with_fallback.assert_called_once_with(v.h.position)
    # That sale was not sent either: a stop is what is left to try, and not another sale.
    assert v.stops == [(_NINETY, Decimal("0.5"))]
    assert v.over


# ---- more than one stop ------------------------------------------------------------------------


def test_the_stops_nearest_the_market_come_back_first() -> None:
    v = _Spot()
    v.stop.quantity = v.stop.leaves_qty = Quantity.from_str("0.6")
    other = v._stop("95", "0.4")
    v.exit("31.5")
    v.cancelled(v.stop)
    assert v.sales == []
    v.cancelled(other)
    v.filled(v.h.sent[-1])
    assert v.stops == [(Decimal(95), Decimal("0.4")), (_NINETY, Decimal("0.3"))]


# ---- what the rest of the strategy does meanwhile ------------------------------------------------


def test_the_repair_of_a_bar_does_not_take_the_coins_back() -> None:
    v = _Spot()
    repair = OrderReconciler(v.h)
    v.h._mode, v.h.config.risk.trade.max_loss_pct = SLTPMode.HYBRID, 0.2
    v.exit()
    v._over(v.stop)
    repair.ensure_exchange_sl_protection(v.h.ctx)
    assert v.stops == []
    v.told()
    v.cancelled(v.h.sent[-1])
    v.h.sent.clear()
    v._over(v.h.orders[v.h.ctx.order_tracker.exchange_sl_order_ids[-1]])
    repair.ensure_exchange_sl_protection(v.h.ctx)
    assert v.stops != [], "and does its work again afterwards"


def test_no_entry_goes_out_while_the_stops_are_down() -> None:
    v = _Spot()
    v.exit()
    enter = Signal(direction=SignalDirection.ENTER_LONG, price=Decimal(105))
    v.signals.execute_entry_for_pair(v.h.ctx, enter, Decimal(10), _BAR)
    assert v.h.sent == []


def test_a_second_exit_waits_with_the_first_and_the_larger_one_counts() -> None:
    v = _Spot()
    v.exit("52.5")
    v.exit()
    v.exit("52.5")
    assert v.h.cancelled == [v.stop.client_order_id]
    v.cancelled(v.stop)
    assert v.sales == [_ONE]


def test_an_entry_against_the_position_waits_for_the_sale() -> None:
    v = _Spot()
    enter = Signal(direction=SignalDirection.ENTER_SHORT, price=Decimal(105))
    v.signals.execute_entry_for_pair(v.h.ctx, enter, Decimal(10), _BAR)
    assert v.h.ctx.entry_after_close is not None
    v.signals.enter_after_close(v.h.ctx)
    assert v.h.ctx.entry_after_close is not None, "the cancel's answer is no close"
    v.cancelled(v.stop)
    v.signals.enter_after_close(v.h.ctx)
    assert v.h.ctx.entry_after_close is not None
    assert v.sales == [_ONE]
    v.cancelled(v.h.sent[-1])
    assert v.h.ctx.entry_after_close is None, "dropped: the sale left the position open"


# ---- scaled exits on ticks ------------------------------------------------------------------------


def test_a_scaled_level_is_sold_once_the_stop_is_down_and_no_level_is_lost() -> None:
    v = _Spot(monitor=scaled_monitor())
    v.h.ctx.tick_monitor.init_position(Decimal(100), True, quantity=_ONE)
    v.last = Decimal(103)
    v.h.tick("103")
    v.h.tick("103")
    assert v.sales == []
    v.cancelled(v.stop)
    assert v.sales == [Decimal("0.5")]
    v.filled(v.h.sent[-1])
    assert v.stops == [(_NINETY, Decimal("0.5"))]
    # Its order carries the level; ending the release does not hand it back to the market.
    assert v.h.ctx.tick_monitor.level_state(1) is TakeProfitLevelState.PENDING


def test_a_full_exit_on_a_tick_needs_no_second_tick() -> None:
    monitor = TickMonitorManager(mode="tick", tp_method="fixed", tp_fixed_pct=Decimal("0.02"))
    monitor.init_position(Decimal(100), True, quantity=_ONE)
    v = _Spot(monitor=monitor)
    v.h.tick("103")
    v.cancelled(v.stop)
    assert v.sales == [_ONE]


def test_a_level_whose_sale_was_given_up_is_offered_again() -> None:
    v = _Spot(monitor=scaled_monitor())
    v.h.ctx.tick_monitor.init_position(Decimal(100), True, quantity=_ONE)
    v.h.tick("103")
    v.cancel_refused(v.stop)
    assert v.over
    v.h.cancelled.clear()
    v.h.tick("103")
    assert v.h.cancelled == [v.stop.client_order_id]


# ---- a shutdown -----------------------------------------------------------------------------------


def test_a_shutdown_that_preserves_puts_the_stop_back_and_sells_nothing() -> None:
    v = _Spot()
    v.exit()
    v.h._shutdown_position_policy = "preserve"
    v.release.shutdown_declared("preserve")
    v.last = Decimal(80)  # not even at a price beyond the stop
    v.cancelled(v.stop)
    assert (v.sales, v.stops) == ([], [(_NINETY, _ONE)])
    v.h._close_position_with_fallback.assert_not_called()


def test_a_shutdown_that_flattens_takes_over() -> None:
    v = _Spot()
    v.exit()
    v.h._shutdown_position_policy = "flatten"
    v.release.shutdown_declared("flatten")
    assert v.over
    v.cancelled(v.stop)
    assert (v.sales, v.stops) == ([], [])


def test_a_stopped_run_leaves_no_timer_and_enters_nothing() -> None:
    v = _Spot()
    v.exit()
    assert timer_name(v.h.ctx) in v.clock.timers
    v.h.ctx.entry_after_close = MagicMock()
    v.release.clear()
    assert v.over
    assert v.h.ctx.entry_after_close is None


def test_the_strategy_passes_on_what_the_release_goes_by() -> None:
    """The engine calls the strategy; each of these is one line there."""
    strategy, event = MagicMock(), MagicMock()
    ctx = strategy._get_context_from_instrument.return_value
    NautilusTradingStrategy.on_order_cancel_rejected(strategy, event)
    strategy._spot_release.cancel_refused.assert_called_once_with(ctx, event.client_order_id)
    for ended in ("canceled", "rejected", "denied", "expired", "filled"):
        strategy._spot_release.advance.reset_mock()
        getattr(NautilusTradingStrategy, f"on_order_{ended}")(strategy, event)
        strategy._spot_release.advance.assert_called_once_with(ctx)
    strategy._spot_release.advance.reset_mock()
    NautilusTradingStrategy._on_bar_risk_hygiene(strategy, event)
    strategy._spot_release.advance.assert_called_once_with(ctx)


# ---- where nothing has to come down -----------------------------------------------------------------


def test_a_margin_account_exits_as_before() -> None:
    v = _Spot()
    v.h.cache.account_for_venue = lambda _venue: NS(account_type=AccountType.MARGIN)
    v.exit()
    assert (v.h.cancelled, v.sales) == ([], [_ONE])


def test_coins_that_nothing_of_the_strategy_holds_are_not_waited_for() -> None:
    v = _Spot()
    v.stop.strategy_id = "somebody else"
    v.exit()
    assert (v.h.cancelled, v.sales, v.over) == ([], [], True)


def test_a_closed_position_does_not_owe_the_next_one_a_stop_at_its_entry() -> None:
    v = _Spot()
    v.h.ctx.break_even_applied = v.h.ctx.break_even_due = True
    v.h.positions = []
    v.h._checkpoint = MagicMock(judged=lambda _what: nullcontext())
    TradeEventHandler(v.h).handle_position_closed(
        NS(instrument_id=v.h.instrument.id, realized_pnl=None, ts_event=0, entry=None)
    )
    assert (v.h.ctx.break_even_applied, v.h.ctx.break_even_due) == (False, False)
