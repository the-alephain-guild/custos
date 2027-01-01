"""An entry against the open position: that position is closed first, the entry follows.

One order that closed the old side and opened the new one opened the old position's size on
top whenever the old stop fired before it. Now the close only reduces, the old stop stays
until the position is closed, and the entry goes out when there is nothing left to close.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit.signals.types import Signal, SignalDirection  # noqa: E402
from custos_toolkit_nautilus.adapter.coordinators import SignalExecutionCoordinator  # noqa: E402
from custos_toolkit_nautilus.adapter.coordinators.signal_execution import (  # noqa: E402
    ENTRY_AFTER_CLOSE_SECS,
)
from custos_toolkit_nautilus.adapter.execution import ExecutionManager  # noqa: E402
from custos_toolkit_nautilus.adapter.protective_replacement import RunDeclaration  # noqa: E402
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode  # noqa: E402
from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy  # noqa: E402
from nautilus_trader.execution import StaticLatencyModel  # noqa: E402
from nautilus_trader.model import (  # noqa: E402
    AccountType,
    Bar,
    OrderSide,
    OrderType,
    Price,
    QuoteTick,
)

from tests.toolkit._protective_harness import any_venue_measured  # noqa: E402,F401
from tests.toolkit._strategy_harness import Harness  # noqa: E402
from tests.toolkit.test_entry_in_flight_on_engine import _STOPS  # noqa: E402
from tests.toolkit.test_protective_checkpoint_on_engine import _engine  # noqa: E402
from tests.toolkit.test_protective_quarantine_on_engine import _bars  # noqa: E402
from tests.toolkit.test_protective_slots_on_engine import (  # noqa: E402
    _HOUR_NS,
    _INSTRUMENT,
    NautilusTradingStrategyConfig,
    _config,
    _enter,
    _Scripted,
    build_nautilus_base_config,
    load_config,
)

pytestmark = pytest.mark.usefixtures("any_venue_measured")

# Strategy-priced stops leave the exit to the strategy.
_MODES = ("exchange", "hybrid", "native_trailing", "tick")
_SEC = 1_000_000_000


class _Gated(_Scripted):
    """Refuses new exposure while told to, as the runner's order gate does, and writes down
    after every event what still covers the position."""

    refusing = False

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.sent: list[str] = []

    def submit_order(self, order, *args, **kwargs):
        if self.refusing and not order.is_reduce_only:
            self.sent.append("refused")
            return False
        self.sent.append("order" if not order.is_reduce_only else "protection")
        return super().submit_order(order, *args, **kwargs)

    def cancel_order(self, order, *args, **kwargs) -> None:
        self.sent.append("cancel")
        super().cancel_order(order, *args, **kwargs)

    def covered(self) -> tuple[Decimal, Decimal]:
        held = sum((p.quantity.as_decimal() for p in self.cache.positions_open()), Decimal(0))
        resting = [
            o
            for o in self.cache.orders()
            if o.is_reduce_only
            and not o.is_closed
            and not o.is_pending_cancel
            and o.order_type.name in _STOPS
        ]
        return held, sum((o.quantity.as_decimal() for o in resting), Decimal(0))


_TAKE_PROFIT = "    take_profit:\n      method:\n        value: fixed\n"


def _in_mode(
    tmp_path, mode: str, script, kind: type[_Gated] = _Gated, *, take_profit: str = _TAKE_PROFIT
) -> _Gated:
    _config(tmp_path, max_loss_pct="0.05", direction="both")
    path = tmp_path / "config.yaml"
    text = path.read_text(encoding="utf-8").replace("value: strategy", f"value: {mode}")
    assert _TAKE_PROFIT in text
    text = text.replace(_TAKE_PROFIT, take_profit)
    path.write_text(text, encoding="utf-8")
    config = NautilusTradingStrategyConfig(**build_nautilus_base_config(load_config(path)))
    return kind(config, script, {})


def _enter_short(amount: str):
    long = _enter(amount)

    def act(s, ctx, bar: Bar):
        signal = long(s, ctx, bar)
        signal.direction = SignalDirection.ENTER_SHORT
        return signal

    return act


def _run(tmp_path, mode: str, script, *, latency=None, quotes=(), bars: int = 6):
    """What each fill left behind, and every order sent, on the simulated exchange."""
    fills: list[tuple[str, Decimal, Decimal]] = []

    class _AtTheFill(_Gated):
        def on_order_filled(self, event) -> None:
            super().on_order_filled(event)
            order = self.cache.order(event.client_order_id)
            net = sum(
                (
                    p.quantity.as_decimal() * (1 if p.is_long else -1)
                    for p in self.cache.positions_open()
                ),
                Decimal(0),
            )
            what = "entry"
            if order.is_reduce_only:
                what = "stop" if order.order_type.name in _STOPS else "close"
                if order.order_type is OrderType.LIMIT:
                    what = "target"
            fills.append((what, net, self.clock.timestamp_ns() / _HOUR_NS))

    strategy = _in_mode(tmp_path, mode, script, _AtTheFill)
    engine = _engine(strategy, _bars(bars), latency=latency)
    size = _INSTRUMENT.make_qty(1_000)
    for hour, at_price in quotes:
        at, price = int(hour * _HOUR_NS), _INSTRUMENT.make_price(Decimal(at_price))
        engine.add_data([QuoteTick(_INSTRUMENT.id, price, price, size, size, at, at)])
    try:
        engine.run()
    finally:
        engine.dispose()
    return [(what, net) for what, net, _ in fills], [at for _, _, at in fills], strategy


@pytest.mark.parametrize("kind", ["market", "limit"])
@pytest.mark.parametrize("mode", _MODES)
def test_the_close_and_the_entry_both_fill_on_the_bar_of_the_signal(tmp_path, mode, kind) -> None:
    """The signal comes once, as from an external source: waiting for the next one would
    leave the new side unopened."""
    left: list = []

    def reverse(s, ctx, bar):
        signal = _enter_short("300")(s, ctx, bar)
        signal.order_type, signal.order_price_offset = kind, Decimal("0")
        return signal

    def look(s, _ctx, _bar) -> None:
        stops = [o for o in s.cache.orders() if o.order_type.name in _STOPS and not o.is_closed]
        left.append((s.covered(), [o.side.name for o in stops]))

    fills, at, _ = _run(tmp_path, mode, {0: _enter("600"), 2: reverse, 3: look})
    assert fills == [("entry", Decimal("6")), ("close", Decimal("0")), ("entry", Decimal("-3"))]
    assert at[1] == at[2]
    three = Decimal("3")
    assert left == [((three, Decimal("0")), []) if mode == "tick" else ((three, three), ["BUY"])]


@pytest.mark.parametrize("mode", ["exchange", "hybrid", "native_trailing"])
def test_the_old_position_keeps_its_stop_until_it_is_closed(tmp_path, mode) -> None:
    seen: list[tuple[Decimal, Decimal]] = []

    class _Watched(_Gated):
        def on_order_submitted(self, event) -> None:
            seen.append(self.covered())

        def on_order_filled(self, event) -> None:
            seen.append(self.covered())
            super().on_order_filled(event)

    script = {0: _enter("600"), 1: lambda *_: seen.clear(), 2: _enter_short("300")}
    engine = _engine(_in_mode(tmp_path, mode, script, _Watched), _bars(5))
    try:
        engine.run()
    finally:
        engine.dispose()
    assert seen[0] == (Decimal("6"), Decimal("6")), "the close is on its way"
    assert all(stop >= held for held, stop in seen[:2])


@pytest.mark.parametrize("mode", ["exchange", "hybrid"])
def test_an_old_stop_that_fires_first_neither_closes_twice_nor_opens_more(tmp_path, mode) -> None:
    """Every order takes 0.004 hours to arrive. Bar 5 sends the close; before it is there the
    price falls through the old stop. The close then has nothing to reduce and is refused."""
    latency = StaticLatencyModel(base_latency_nanos=int(0.004 * _HOUR_NS))
    quotes = ((2.45, "100"), (2.95, "100"), (5.002, "88"), (5.0045, "88"), (5.5, "88"))
    script = {0: _enter("600"), 3: _enter_short("300")}
    fills, _, strategy = _run(tmp_path, mode, script, latency=latency, quotes=quotes)
    assert fills[:3] == [("entry", Decimal("6")), ("stop", Decimal("0")), ("entry", Decimal("-3"))]
    # The bar's own price is far above the short's stop, which rests by then.
    assert fills[3:] == [("stop", Decimal("0"))]


# ---- what keeps the entry from following ----------------------------------------------


@pytest.mark.parametrize("mode", _MODES)
def test_a_known_hold_leaves_the_old_position_alone(tmp_path, mode) -> None:
    seen: list[tuple[Decimal, Decimal]] = []

    def held(s, ctx, bar):
        seen.append(s.covered())
        s.hold_new_exposure(True)
        return _enter_short("600")(s, ctx, bar)

    script = {0: _enter("600"), **dict.fromkeys(range(2, 5), held)}
    fills, _, strategy = _run(tmp_path, mode, script)
    assert fills == [("entry", Decimal("6"))]
    assert set(seen) == {(Decimal("6"), Decimal("0" if mode == "tick" else "6"))}
    assert "cancel" not in strategy.sent


@pytest.mark.parametrize("mode", _MODES)
def test_an_entry_refused_after_the_close_leaves_the_account_flat(tmp_path, mode) -> None:
    def refused(s, ctx, bar):
        s.refusing = True
        return _enter_short("600")(s, ctx, bar)

    fills, _, strategy = _run(tmp_path, mode, {0: _enter("600"), 2: refused})
    assert fills == [("entry", Decimal("6")), ("close", Decimal("0"))]
    assert strategy.sent.count("refused") == 1


class _Reversing:
    """A long of one on the harness, with its stop, and the coordinator under test."""

    def __init__(self, **signal) -> None:
        self.h = h = Harness(mode=SLTPMode.EXCHANGE)
        h.now_ns = 1_000 * _SEC
        h.cache.account_for_venue = lambda _venue: NS(account_type=AccountType.MARGIN)
        h.ctx.execution_manager = ExecutionManager(h.order_factory, h.cache, h.log)
        h._entry_gates_pass = MagicMock(return_value=True)
        h._signal_execution_coordinator = self.c = SignalExecutionCoordinator(h)
        self.signal = Signal(direction=SignalDirection.ENTER_SHORT, price=Decimal("100"), **signal)

    def reverse(self) -> NS:
        """Send the signal; the close it caused."""
        self.c.execute_entry_for_pair(
            self.h.ctx, self.signal, Decimal("200"), NS(close=Price.from_str("100.00"))
        )
        (close,) = self.h.sent
        assert close.is_reduce_only
        self.h.sent.clear()
        return close

    def ends(self, close: NS, *, flat: bool) -> list[NS]:
        """The close is over. What was sent then."""
        close.is_open, close.is_closed = False, True
        if flat:
            self.h.flat()
        self.c.enter_after_close(self.h.ctx)
        return self.h.sent


def _warned(h: Harness) -> str:
    return " ".join(call.args[0] for call in h.log.warning.call_args_list)


def test_the_entry_has_its_own_size_and_not_the_old_positions() -> None:
    r = _Reversing()
    (entry,) = r.ends(r.reverse(), flat=True)
    assert not entry.is_reduce_only
    assert Decimal(str(entry.quantity)) == Decimal("2")
    assert r.h.ctx.order_tracker.entry_order_id == entry.client_order_id
    r.h.sent.clear()
    r.c.enter_after_close(r.h.ctx)
    assert r.h.sent == [], "once"


def test_nothing_opens_while_the_close_has_no_answer() -> None:
    """The stop has closed the position, and the close is still on its way: it may trade."""
    r = _Reversing()
    close = r.reverse()
    r.h.flat()
    r.c.enter_after_close(r.h.ctx)
    assert r.h.sent == []
    assert len(r.ends(close, flat=True)) == 1


@pytest.mark.parametrize("ended", ["rejected", "canceled", "denied", "expired"])
def test_however_the_close_ends_the_entry_is_looked_at_then(ended) -> None:
    ctx = object()
    strategy = MagicMock(_get_context_from_instrument=lambda _instrument: ctx)
    getattr(NautilusTradingStrategy, f"on_order_{ended}")(strategy, MagicMock())
    strategy._signal_execution_coordinator.enter_after_close.assert_called_once_with(ctx)


def test_nothing_opens_after_a_close_that_filled_in_part_or_was_refused() -> None:
    r = _Reversing()
    assert r.ends(r.reverse(), flat=False) == []
    assert "a position is still open" in _warned(r.h)
    r.h.flat()
    r.c.enter_after_close(r.h.ctx)
    assert r.h.sent == [], "the signal is spent, also when the position closes later"


@pytest.mark.parametrize(
    ("max_lag", "after", "enters"),
    [
        (None, ENTRY_AFTER_CLOSE_SECS, True),
        (None, ENTRY_AFTER_CLOSE_SECS + 1, False),
        (10, 10, True),
        (10, 11, False),
        (3600, ENTRY_AFTER_CLOSE_SECS + 1, False),
    ],
)
def test_the_signal_is_good_for_thirty_seconds_or_for_its_own_shorter_time(
    max_lag, after, enters
) -> None:
    r = _Reversing(**({} if max_lag is None else {"timestamp": 1_000 * _SEC, "max_lag": max_lag}))
    close = r.reverse()
    r.h.now_ns += after * _SEC
    assert len(r.ends(close, flat=True)) == enters
    assert ("took longer" in _warned(r.h)) is not enters


def test_the_risk_limits_are_asked_again_after_the_close() -> None:
    r = _Reversing()
    close = r.reverse()
    r.h._entry_gates_pass.return_value = False
    assert r.ends(close, flat=True) == []
    assert "The account stays flat" in _warned(r.h)


def test_a_hold_that_began_during_the_close_leaves_the_account_flat() -> None:
    r = _Reversing()
    close = r.reverse()
    r.h.new_exposure_held = True
    assert r.ends(close, flat=True) == []


def test_no_balance_before_a_reversal_keeps_the_position_and_stop() -> None:
    r = _Reversing(amount=Decimal("200"))
    r.h._equity_provider.entry_balance = lambda: Decimal(0)
    r.c.execute_entry_for_pair(r.h.ctx, r.signal, Decimal(0), NS(close=Price.from_str("100.00")))
    assert r.h.sent == [] and r.h.cancelled == []
    assert r.h.ctx.entry_after_close is None
    assert "free quote balance" in _warned(r.h)


def test_losing_funds_after_a_reversal_close_does_not_open_the_other_side() -> None:
    r = _Reversing(amount=Decimal("200"))
    close = r.reverse()
    r.h._equity_provider.entry_balance = lambda: Decimal(0)
    assert r.ends(close, flat=True) == []
    assert r.h.ctx.entry_after_close is None
    assert "free quote balance" in _warned(r.h)


def test_a_close_the_runner_refuses_leaves_everything_as_it_was() -> None:
    r = _Reversing()
    r.h.submit_order = lambda _order: False
    r.c.execute_entry_for_pair(
        r.h.ctx, r.signal, Decimal("200"), NS(close=Price.from_str("100.00"))
    )
    assert (r.h.sent, r.h.cancelled, r.h.ctx.entry_after_close) == ([], [], None)


def test_the_newest_signal_decides() -> None:
    r = _Reversing()
    close = r.reverse()
    leave = Signal(direction=SignalDirection.EXIT_LONG, price=Decimal("100"))
    r.c.execute_exit_for_pair(r.h.ctx, leave, NS(close=Price.from_str("100.00")))
    assert r.ends(close, flat=True) == []


def test_a_stop_of_the_deployment_ends_the_wait() -> None:
    r = _Reversing()
    close = r.reverse()
    r.h._shutdown_position_policy = "preserve"
    assert r.ends(close, flat=True) == []


def test_a_restart_during_the_close_opens_nothing(tmp_path) -> None:
    """The wait is nowhere but in the process: not in what the strategy saves, and a new
    process finds the account flat and waits for a signal of its own."""
    saved: list[tuple[dict, dict]] = []

    def reverse(s, ctx, bar):
        saved.append((s.on_save(), {}))
        return _enter_short("300")(s, ctx, bar)

    class _Dies(_Gated):
        def submit_order(self, order, *args, **kwargs):
            if self.sent.count("protection") and order.order_type is OrderType.MARKET:
                (ctx,) = self._contexts.values()
                assert ctx.entry_after_close is not None
                saved.append((self.on_save(), {}))
            return super().submit_order(order, *args, **kwargs)

    first = _in_mode(tmp_path, "exchange", {0: _enter("600"), 2: reverse}, _Dies)
    engine = _engine(first, _bars(5))
    try:
        engine.run()
    finally:
        engine.dispose()
    assert saved[1][0] == saved[0][0] != {}
    second = _in_mode(tmp_path, "exchange", {}, _Gated)
    engine = _engine(second, _bars(5))
    second.on_load(saved[1][0])
    try:
        engine.run()
    finally:
        engine.dispose()
    assert second.sent == []


def test_an_add_the_gate_refuses_is_not_one_more_entry() -> None:
    h = Harness(mode=SLTPMode.EXCHANGE)
    h.submit_order = lambda _order: False
    before = h.ctx.position_tracker.entry_state()
    signal = Signal(direction=SignalDirection.ENTER_LONG, price=Decimal("100"))
    SignalExecutionCoordinator(h).execute_entry_for_pair(
        h.ctx, signal, Decimal("100"), NS(close=Price.from_str("120.00"))
    )
    assert h.ctx.position_tracker.entry_state() == before


# ---- the other move that takes a stop down first --------------------------------------


@pytest.mark.parametrize(
    ("account", "held", "moves"),
    [("CASH", True, False), ("CASH", False, True), ("MARGIN", True, True), (None, True, False)],
)
def test_break_even_waits_where_the_new_stop_would_be_refused(account, held, moves) -> None:
    h = Harness(mode=SLTPMode.EXCHANGE)
    h.cache.account_for_venue = lambda _venue: account and NS(account_type=account)
    h.config.risk.trade.stop_loss = NS(break_even=NS(enabled=True, activation_pct=Decimal("0.01")))
    h._risk_manager.should_move_to_break_even.return_value = True
    h.new_exposure_held = held
    h._sltp_coordinator.move_stop_to_break_even = MagicMock()
    SignalExecutionCoordinator(h).manage_positions_for_pair(h.ctx, NS(close=Decimal("105")))
    assert h._sltp_coordinator.move_stop_to_break_even.called is moves


def test_the_break_even_move_owed_from_a_hold_is_made_when_it_ends() -> None:
    h = Harness(mode=SLTPMode.EXCHANGE)
    h.cache.account_for_venue = lambda _venue: NS(account_type="CASH")
    h.config.risk.trade.stop_loss = NS(break_even=NS(enabled=True, activation_pct=Decimal("0.01")))
    entry = h.ctx.position_tracker.first_entry_price
    move = h._sltp_coordinator.move_stop_to_break_even = MagicMock()
    manage = SignalExecutionCoordinator(h).manage_positions_for_pair

    def bar(offset: str, *, reached: bool, held: bool) -> bool:
        move.reset_mock()
        h._risk_manager.should_move_to_break_even.return_value = reached
        h.new_exposure_held = held
        manage(h.ctx, NS(close=entry + Decimal(offset)))
        return move.called

    assert not bar("5", reached=True, held=True)
    assert not bar("-1", reached=False, held=False), "a stop at the entry would fire at once"
    assert bar("0.5", reached=False, held=False), "below the trigger again, and still owed"
    assert not bar("0.5", reached=False, held=False), "made once"


def _live_reversal() -> _Reversing:
    r = _Reversing()
    r.h.run_declaration = RunDeclaration.of("live")
    return r


def _live_bar(r: _Reversing, *, reverse=False, side=SignalDirection.EXIT_LONG):
    bar = NS(close=Price.from_str("100.00"))
    if reverse:
        r.c.execute_entry_for_pair(r.h.ctx, r.signal, Decimal("200"), bar)
    else:
        r.c.execute_exit_for_pair(r.h.ctx, Signal(direction=side, price=Decimal("100")), bar)


@pytest.mark.parametrize("queue", ["open", "inflight", "emulated"])
@pytest.mark.parametrize("reverse", [False, True])
def test_live_bar_waits_for_a_partial_close_after_the_timer(queue, reverse):
    r = _live_reversal()
    h = r.h
    close = r.reverse()
    close.filled_qty = Decimal("0.4")
    close.leaves_qty = h.position.quantity = Decimal("0.6")
    if queue != "open":
        close.is_open = False
        setattr(h.cache, "orders_" + queue, lambda **kw: [close])
    h.advance(6)
    _live_bar(r, reverse=reverse)
    assert not h.sent and not h.cancelled
    close.is_closed, close.is_open = True, False
    _live_bar(r, reverse=reverse)
    (remaining,) = h.sent
    assert remaining.is_reduce_only and Decimal(str(remaining.quantity)) == Decimal("0.6")


@pytest.mark.parametrize("reduce_only", [False, True])
def test_live_bar_waits_for_a_recovered_market_exit_without_tracker_history(reduce_only):
    r = _live_reversal()
    h = r.h
    existing = h.order(
        OrderType.MARKET, order_side=OrderSide.SELL, quantity=Decimal("1"), reduce_only=reduce_only
    )
    _live_bar(r, reverse=True)
    assert h.sent == [] and h.ctx.entry_after_close is None
    assert not h.cancelled
    existing.is_open, existing.is_closed = False, True
    _live_bar(r)
    assert len(h.sent) == 1


def test_live_reversal_during_rejection_cooldown_does_not_arm_an_entry():
    r = _live_reversal()
    r.h.ctx.order_tracker.set_close_cooldown(r.h.now_ns, 60 * _SEC)
    _live_bar(r, reverse=True)
    r.h.flat()
    r.c.enter_after_close(r.h.ctx)
    assert not r.h.sent and r.h.ctx.entry_after_close is None


def test_live_reversal_does_not_turn_a_missing_close_into_permission_to_enter():
    r = _live_reversal()
    close = r.reverse()
    r.h.orders.pop(close.client_order_id)
    r.h.flat()
    r.c.enter_after_close(r.h.ctx)
    assert not r.h.sent


def test_live_bar_rechecks_the_position_side_before_using_the_plain_attempt():
    r = _live_reversal()
    r.h.ctx.order_tracker.record_reduce_only_refusal()
    _live_bar(r, side=SignalDirection.EXIT_SHORT)
    assert not r.h.sent
    assert not r.h.ctx.order_tracker.plain_close_submitted


def test_live_bar_keeps_a_synchronous_rejection_backoff():
    r = _live_reversal()

    def refused(order):
        r.h.sent.append(order)
        order.is_open, order.is_closed = False, True
        r.h.ctx.order_tracker.set_close_cooldown(r.h.now_ns, 60 * _SEC)

    r.h.submit_order = refused
    _live_bar(r)
    r.h.advance(6)
    _live_bar(r)
    assert len(r.h.sent) == 1


def test_live_bar_waits_for_terminal_evidence_before_a_fresh_entry_from_flat():
    r = _live_reversal()
    h = r.h
    active = r.reverse()
    h.flat()
    h.advance(6)
    _live_bar(r, reverse=True)
    assert not h.sent
    active.is_closed, active.is_open = True, False
    _live_bar(r, reverse=True)
    assert len(h.sent) == 1
    assert h.sent[0].side == OrderSide.SELL


def test_live_bar_close_preserves_the_guard_and_uses_the_full_short_position():
    r = _live_reversal()
    h = r.h
    h.position.is_long, h.position.is_short = False, True
    stop = h.order(
        OrderType.STOP_MARKET, order_side=OrderSide.BUY, quantity=Decimal("1"), reduce_only=True
    )
    h.ctx.order_tracker.add_sl_order(stop.client_order_id, Decimal("1"))
    _live_bar(r, side=SignalDirection.EXIT_SHORT)
    (close,) = h.sent
    assert close.is_reduce_only and close.side == OrderSide.BUY
    assert not h.cancelled and h.ctx.order_tracker.sl_order_ids == [stop.client_order_id]


def test_live_reversal_requires_one_current_position():
    r = _live_reversal()
    h = r.h
    h.positions.append(NS(**vars(h.position)))
    _live_bar(r)
    assert not h.sent and not h.cancelled
