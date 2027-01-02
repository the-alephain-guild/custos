"""Which orders the host judges when it stops or contains a deployment, and by what quantity.

An order reaches the market also when it does not rest there yet: the venue may not have
answered it, or the emulator holds it. And one that rests may have filled in part, after
which only what is left of it can still trade. The host, the toolkit strategy and the order
gate are the real ones; the venue is a simulated one, here with a delay before it answers.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace

import pytest
from structlog.testing import capture_logs

pytest.importorskip("nautilus_trader")

from nautilus_trader.backtest import BacktestEngine  # noqa: E402
from nautilus_trader.config import BacktestEngineConfig, LoggerConfig  # noqa: E402
from nautilus_trader.model import (  # noqa: E402
    AccountType,
    Currency,
    Money,
    OmsType,
    OrderSide,
    QuoteTick,
    TimeInForce,
    Venue,
)
from nautilus_trader.testkit.providers import TestInstrumentProvider  # noqa: E402
from nautilus_trader.trading import Strategy, StrategyConfig  # noqa: E402

from custos.engines.nautilus.host import NtTradingNodeHost  # noqa: E402
from custos.engines.nautilus.runner_safety import NautilusCachedOrderSemantics  # noqa: E402
from tests.engines.nautilus.test_flatten_asks_the_order_gate_first import (  # noqa: E402
    _gated,
    _limit,
    _open,
    _stop_refused,
)
from tests.engines.nautilus.test_protective_stops_through_the_host import (  # noqa: E402
    _dropped_on_this_thread,  # noqa: F401 - what a module of real strategies needs
    _entered,
    _over,
    _Runs,
)
from tests.fixtures.leverage import account_at_the_signed_leverage  # noqa: E402, F401
from tests.toolkit.test_protective_slots_on_engine import _INSTRUMENT, _enter  # noqa: E402

D = Decimal
_STOPS = [(D("6"), D("90.0"))]


def _policy(position_policy: str) -> dict:
    return {
        "schema_version": 1,
        "position_policy": position_policy,
        "confirmation_timeout_secs": 60,
    }


@pytest.fixture
def slow(tmp_path, monkeypatch):
    """A venue that answers after five seconds of its own time, which passes on its ticks."""
    made = _Runs(tmp_path, monkeypatch, answers_after_secs=5)
    yield made
    _over(made)


@pytest.fixture
def runs(tmp_path, monkeypatch):
    made = _Runs(tmp_path, monkeypatch)
    yield made
    _over(made)


def _status(runs: _Runs, order_id) -> str:
    return runs.venue.cache.order(order_id).status.name


def _cancelled(strategy) -> list:
    """Record the cancels the host asks for from now on."""
    asked: list = []
    cancel = strategy.cancel_order

    def cancels(order_id, *args, **options) -> None:
        asked.append(order_id)
        cancel(order_id, *args, **options)

    strategy.cancel_order = cancels
    return asked


async def _entered_slowly(slow: _Runs, position_policy: str):
    """Six bought at 100 and protected at 90, once the venue has answered."""
    strategy = await slow.deploy({1: _enter("600")}, policy=_policy(position_policy))
    for _ in range(3):
        await slow.bar()
    await _turns()
    assert (slow.held, slow.stops) == ([6.0], _STOPS)
    return strategy


async def _turns(count: int = 20) -> None:
    for _ in range(count):
        await asyncio.sleep(0)


# ---- orders that do not rest at the venue yet ------------------------------------------------


@pytest.mark.parametrize("position_policy", ["preserve", "flatten"])
async def test_a_stop_is_not_confirmed_over_an_entry_the_venue_has_not_answered(
    slow, position_policy
) -> None:
    """It may still be accepted and fill. It is withdrawn, and the stop waits for the word."""
    await slow.deploy(policy=_policy(position_policy))
    slow.venue.quiet = True  # no time passes, and nothing is answered
    entry = _limit(slow, OrderSide.BUY, "50")
    await _turns(3)
    slow.venue.tick()
    assert (_status(slow, entry), _open(slow)) == ("SUBMITTED", set())
    asked = _cancelled(slow.strategy)
    with capture_logs() as events:
        stopping = asyncio.create_task(slow.stop())
        await _turns()
        assert not stopping.done()
        assert not [e for e in events if e["event"].endswith("_confirmed")]
        assert asked == [entry]
        slow.venue.quiet = False
        await asyncio.wait_for(stopping, timeout=5)
    assert f"nt_shutdown_{position_policy}_confirmed" in [e["event"] for e in events]
    assert _status(slow, entry) == "CANCELED"


async def test_a_preserving_stop_leaves_a_protective_order_on_its_way(slow) -> None:
    await _entered_slowly(slow, "preserve")
    slow.venue.quiet = True
    target = _limit(slow, OrderSide.SELL, "150", reduce_only=True)
    await _turns(3)
    slow.venue.tick()
    assert _status(slow, target) == "SUBMITTED"
    asked = _cancelled(slow.strategy)
    stopping = asyncio.create_task(slow.stop())
    await _turns()
    slow.venue.quiet = False
    await asyncio.wait_for(stopping, timeout=5)
    assert asked == []
    assert _status(slow, target) in {"SUBMITTED", "ACCEPTED"} and slow.held == [6.0]


async def test_a_flatten_waits_for_its_own_close_and_does_not_withdraw_it(slow) -> None:
    """The close is on its way far longer than the host waits before it would ask again. And it
    is not sent before the venue has said that the stop is gone."""
    strategy = await _entered_slowly(slow, "flatten")
    (stop,) = _open(slow)
    slow.host._shutdown_close_retry_secs = 0
    slow.host._containment_confirm_secs = 0
    asked = _cancelled(strategy)
    closes, resting = slow.host.flatten_positions, []

    async def closes_with(*args) -> None:
        resting.append(_open(slow))
        await closes(*args)

    slow.host.flatten_positions = closes_with
    await asyncio.wait_for(slow.stop(), timeout=10)
    assert slow.held == [] and slow.resting == []
    assert set(asked) == {stop}
    assert resting and not any(resting)


async def test_a_flatten_asks_for_no_second_close_while_the_first_may_still_fill(slow) -> None:
    """Withdrawing nothing is not the same as nothing being there: the close on its way only
    reduces, so it is not withdrawn, and while it may still fill no other close is asked for,
    however long the host waits before it would ask again."""
    strategy = await _entered_slowly(slow, "flatten")
    slow.host._shutdown_close_retry_secs = 0
    slow.host._containment_confirm_secs = 0
    closes, asked_for = slow.host.flatten_positions, []

    async def counted(*args) -> None:
        asked_for.append([str(o.client_order_id) for o in slow.venue.cache.orders_inflight()])
        await closes(*args)

    slow.host.flatten_positions = counted
    _cancelled(strategy)
    await asyncio.wait_for(slow.stop(), timeout=10)
    assert slow.held == [] and slow.resting == []
    assert asked_for == [[]], "one close, asked for with none on its way"


async def test_an_entry_on_its_way_is_withdrawn_while_no_close_would_go_out(slow) -> None:
    strategy = await _entered_slowly(slow, "flatten")
    slow.venue.quiet = True
    entry = _limit(slow, OrderSide.BUY, "50")
    await _turns(3)
    slow.venue.tick()
    assert _status(slow, entry) == "SUBMITTED"
    asked = _cancelled(strategy)
    _gated(slow, "awaiting release")
    refused = await _stop_refused(slow)
    assert refused.position_protected and asked == [entry]


async def test_containment_is_not_confirmed_over_an_entry_it_could_not_ask_about(slow) -> None:
    """The account's allowance of requests is spent, so its cancel waits for a later one."""
    await slow.deploy()
    slow.venue.quiet = True
    slow.host._containment_confirm_secs = 0.02
    entry = _limit(slow, OrderSide.BUY, "50")
    await _turns(3)
    slow.venue.tick()
    allowance = slow.host._cancel_discipline(slow.instance)._partition
    allowance.take = lambda: False
    with capture_logs() as events:
        await slow.host.flatten_positions(slow.instance, "drawdown_breach")
    assert _status(slow, entry) == "SUBMITTED"
    names = [e["event"] for e in events]
    assert "nt_containment_not_confirmed" in names and "nt_containment_confirmed" not in names
    del allowance.take
    slow.venue.quiet = False
    await slow.stop()


async def test_containment_withdraws_an_entry_on_its_way_and_waits_for_the_word(slow) -> None:
    await slow.deploy()
    slow.venue.quiet = True
    slow.host._containment_confirm_secs = 5
    entry = _limit(slow, OrderSide.BUY, "50")
    await _turns(3)
    slow.venue.tick()
    asked = _cancelled(slow.strategy)
    with capture_logs() as events:
        containing = asyncio.create_task(
            slow.host.flatten_positions(slow.instance, "drawdown_breach")
        )
        await _turns()
        assert asked == [entry] and not containing.done()
        slow.venue.quiet = False
        await asyncio.wait_for(containing, timeout=5)
    assert "nt_containment_confirmed" in [e["event"] for e in events]
    assert _status(slow, entry) == "CANCELED"
    await slow.stop()


async def test_containment_does_not_withdraw_its_own_close_beside_a_protective_sale(slow) -> None:
    """Neither says that it only reduces, as on a spot venue, and each is for all that is
    held. Judged together one of them would be too many."""
    strategy = await _entered_slowly(slow, "preserve")
    (stop,) = _open(slow)
    Strategy.cancel_order(strategy, stop)
    sale = strategy.order_factory.limit(
        instrument_id=_INSTRUMENT.id,
        order_side=OrderSide.SELL,
        quantity=_INSTRUMENT.make_qty(6),
        price=_INSTRUMENT.make_price(D("150")),
    )
    Strategy.submit_order(strategy, sale)
    await _turns()
    assert _open(slow) == {sale.client_order_id}
    closes: list = []

    def sells(_instrument_id) -> None:
        if closes:
            return
        close = strategy.order_factory.market(
            instrument_id=_INSTRUMENT.id,
            order_side=OrderSide.SELL,
            quantity=_INSTRUMENT.make_qty(6),
        )
        closes.append(close.client_order_id)
        Strategy.submit_order(strategy, close)

    strategy.close_all_positions_with_fallback = sells
    asked = _cancelled(strategy)
    slow.host._containment_retry_secs = 0
    slow.venue.quiet = True
    slow.host._containment_confirm_secs = 5
    containing = asyncio.create_task(slow.host.flatten_positions(slow.instance, "drawdown_breach"))
    await _turns(3)
    slow.venue.tick()
    assert [_status(slow, close) for close in closes] == ["SUBMITTED"]
    await _turns()
    assert asked == [] and not containing.done()
    slow.venue.quiet = False
    await asyncio.wait_for(containing, timeout=5)
    # Nothing is held any more, so what is left of the sale could only sell short.
    assert slow.held == [] and asked == [sale.client_order_id]
    await slow.stop()


def test_the_orders_judged_are_every_one_not_closed_each_once() -> None:
    resting, changing, sent, held, built, done = (
        SimpleNamespace(client_order_id=name, is_reduce_only=False, is_closed=name == "done")
        for name in ("resting", "changing", "sent", "held", "built", "done")
    )
    cache = SimpleNamespace(
        positions_open=lambda **_by: ["position"],
        orders=lambda: [resting, changing, sent, held, built, done],
        orders_open=lambda: [resting, changing],
        orders_inflight=lambda: [changing, sent],
        orders_emulated=lambda: [held],
    )
    runtime = SimpleNamespace(cache=cache)
    positions, orders = NtTradingNodeHost._open_venue_state(runtime)
    assert (positions, orders) == (["position"], [resting, changing, sent, held, built])
    # One that is being changed rests there; one just built, as a native close leaves it, is
    # on its way. One nobody can judge counts as adding risk.
    split = NtTradingNodeHost()._resting_and_adding("instance", runtime, orders)
    assert split == ([resting, changing, held], [sent, built])


# ---- orders that filled in part --------------------------------------------------------------


async def test_a_plain_sale_filled_in_part_is_not_withdrawn_for_a_close_that_cannot_go(
    runs,
) -> None:
    """As a spot venue's protection, which carries no reduce-only flag. Four are held and four
    are left of an order for six, which can sell what is held and no more."""
    strategy = await _entered(runs, policy=_policy("flatten"))
    runs.venue.quiet = True
    (stop,) = _open(runs)
    Strategy.cancel_order(strategy, stop)
    runs.venue.tick()
    sale = strategy.order_factory.limit(
        instrument_id=_INSTRUMENT.id,
        order_side=OrderSide.SELL,
        quantity=_INSTRUMENT.make_qty(6),
        price=_INSTRUMENT.make_price(D("101")),
    )
    Strategy.submit_order(strategy, sale)
    runs.venue.tick()
    runs.venue.tick("101", size=1)  # a quote and a trade, one each
    order = runs.venue.cache.order(sale.client_order_id)
    assert (order.quantity, order.leaves_qty) == (_INSTRUMENT.make_qty(6), _INSTRUMENT.make_qty(4))
    assert runs.held == [4.0]
    gate = _gated(runs, "awaiting release")
    refused = await _stop_refused(runs)
    assert not refused.protection_withdrawn
    assert sale.client_order_id in _open(runs)
    gate.state = "released"
    runs.venue.quiet = False
    await runs.stop()
    assert (runs.held, runs.resting) == ([], [])


_SPOT = TestInstrumentProvider.btcusdt_binance()


class _Sells(Strategy):
    """Holds 6 of a spot asset and rests sales of it, one of them filled in part."""

    sales: list[int]

    def __init__(self, config: StrategyConfig) -> None:
        super().__init__(config)
        self._quotes = 0
        self.judged: list = []

    def on_start(self) -> None:
        self.subscribe_quotes(_SPOT.id)

    def on_quote(self, _tick) -> None:
        self._quotes += 1
        if self._quotes == 1:
            self.submit_order(
                self.order_factory.market(
                    instrument_id=_SPOT.id,
                    order_side=OrderSide.BUY,
                    quantity=_SPOT.make_qty(6),
                    time_in_force=TimeInForce.IOC,
                )
            )
        elif self._quotes == 2:
            for quantity in self.sales:
                self.submit_order(
                    self.order_factory.limit(
                        instrument_id=_SPOT.id,
                        order_side=OrderSide.SELL,
                        quantity=_SPOT.make_qty(quantity),
                        price=_SPOT.make_price(81_000),
                    )
                )
        elif self._quotes == 4:
            orders = self.cache.orders_open()
            left = {o.client_order_id: o.leaves_qty.as_decimal() for o in orders}
            adding = NtTradingNodeHost()._risk_increasing_orders(
                "instance", SimpleNamespace(cache=self.cache), orders
            )
            semantics = NautilusCachedOrderSemantics(self.cache)
            (position,) = self.cache.positions_open()
            self.held = position.quantity.as_decimal()
            self.judged = [
                (left[o.client_order_id], all(o is not each for each in adding)) for o in orders
            ]
            self.submitted_again = [semantics.order_is_risk_reducing(o) for o in orders]


def _judge(sales: list[int]) -> _Sells:
    """What becomes of the resting ``sales`` once two of the six were sold by the first."""
    engine = BacktestEngine(
        BacktestEngineConfig(logging=LoggerConfig(bypass_logging=True), run_analysis=False)
    )
    engine.add_venue(
        Venue("BINANCE"),
        OmsType.NETTING,
        AccountType.CASH,
        [Money.from_str("1000000 USDT"), Money(0, Currency.from_str("BTC"))],
        liquidity_consumption=True,
    )
    engine.add_instrument(_SPOT)
    quotes = [(80_000, 10), (80_000, 10), (81_000, 2), (80_000, 10), (80_000, 10)]
    engine.add_data(
        [
            QuoteTick(
                _SPOT.id,
                _SPOT.make_price(price),
                _SPOT.make_price(price),
                _SPOT.make_qty(size),
                _SPOT.make_qty(size),
                n * 10**9,
                n * 10**9,
            )
            for n, (price, size) in enumerate(quotes, start=1)
        ]
    )
    strategy = _Sells(StrategyConfig())
    strategy.sales = sales
    engine.add_strategy(strategy)
    try:
        engine.run()
    finally:
        engine.dispose()
    return strategy


def test_a_spot_sale_filled_in_part_is_judged_by_what_is_left_of_it() -> None:
    strategy = _judge([6])
    assert (strategy.held, strategy.judged) == (D("4"), [(D("4"), True)])
    # Sent now, an order for six would be more than is held: that judgement is the gate's.
    assert strategy.submitted_again == [False]


_LONG = {"is_long": True, "is_short": False}
_SHORT = {"is_long": False, "is_short": True}


def _stop_order(side: str = "SELL", left: str = "6", **changes) -> SimpleNamespace:
    return SimpleNamespace(
        **{
            "side": f"OrderSide.{side}",
            "leaves_qty": left,
            "order_type": "STOP_MARKET",
            "is_reduce_only": True,
            "is_quote_quantity": False,
            "is_pending_cancel": False,
            "is_pending_update": False,
            "strategy_id": "S-1",
            **changes,
        }
    )


@pytest.mark.parametrize(
    ("side", "orders", "protected"),
    [
        (_LONG, [_stop_order()], True),
        (_SHORT, [_stop_order("BUY")], True),
        (_LONG, [_stop_order(left="4"), _stop_order(left="2")], True),
        (_LONG, [_stop_order(left="5")], False),
        (_LONG, [], False),
        (_LONG, [_stop_order("BUY")], False),
        (_LONG, [_stop_order(is_pending_cancel=True)], False),
        # An amendment the venue has not answered: it may rest for less than it says.
        (_LONG, [_stop_order(is_pending_update=True)], False),
        (_LONG, [_stop_order(is_quote_quantity=True)], False),
        (_LONG, [_stop_order(order_type="LIMIT")], False),
        (_LONG, [_stop_order(order_type="MARKET_IF_TOUCHED")], False),
        (_LONG, [_stop_order(order_type="TRAILING_STOP_MARKET")], True),
        # Without the flag, as on a spot venue: the holder's own only.
        (_LONG, [_stop_order(is_reduce_only=False)], True),
        (_LONG, [_stop_order(is_reduce_only=False, strategy_id="S-2")], False),
    ],
)
def test_a_position_is_protected_by_stops_that_rest_for_all_of_it(side, orders, protected) -> None:
    position = SimpleNamespace(instrument_id="X", quantity="6", strategy_id="S-1", **side)
    cache = SimpleNamespace(orders_open=lambda instrument_id: orders)
    assert NautilusCachedOrderSemantics(cache).position_is_protected(position) is protected


def test_what_a_part_filled_sale_claims_of_the_position_is_what_is_left_of_it() -> None:
    """Four are held, three are left of the first: the second fits, a third one does not."""
    strategy = _judge([5, 1, 1])
    assert strategy.held == D("4")
    assert sorted(strategy.judged) == [(D("1"), False), (D("1"), True), (D("3"), True)]
