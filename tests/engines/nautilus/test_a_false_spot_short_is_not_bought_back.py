"""A spot account cannot be short, so nothing is bought back when the engine says it is.

The engine starts without the position, the account has the coins, and a sale of them
fills: the engine books a short. No close of it goes out. A buy the strategy decided on is
its own, as for one that goes by the account's balance, and counts as one that adds.

Real NautilusTrader types throughout: a cash account on a ``BacktestEngine``, which sells
coins it began with, and the gate's semantics reading that engine's cache.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

import pytest

pytest.importorskip("nautilus_trader")

from nautilus_trader.backtest import BacktestEngine  # noqa: E402
from nautilus_trader.config import BacktestEngineConfig, LoggerConfig  # noqa: E402
from nautilus_trader.model import (  # noqa: E402
    AccountType,
    Money,
    OmsType,
    OrderSide,
    QuoteTick,
    Venue,
)
from nautilus_trader.testkit.providers import TestInstrumentProvider  # noqa: E402
from nautilus_trader.trading import Strategy, StrategyConfig  # noqa: E402

from custos.core.fallback_breaker import (  # noqa: E402
    FallbackBreaker,
    FallbackBreakerConfig,
)
from custos.core.order_reservation_boundary import RunnerReservationBoundary  # noqa: E402
from custos.engines.nautilus.runner_safety import (  # noqa: E402
    NautilusCachedOrderSemantics,
    RunnerSafetyOrderGate,
)

_SPOT = TestInstrumentProvider.btcusdt_binance()
_VENUE = Venue("BINANCE")
_RUNTIME = UUID("20000000-0000-4000-8000-000000000001")
_REASON = "custos_runner_false_spot_short"


class _SellsWhatItNeverBought(Strategy):
    def __init__(self, config: StrategyConfig) -> None:
        super().__init__(config)
        self._quotes = 0
        self.drafts: dict[str, object] = {}

    def on_start(self) -> None:
        self.subscribe_quotes(_SPOT.id)

    def on_quote(self, tick) -> None:
        self._quotes += 1
        if self._quotes == 1:
            self.submit_order(self._market(OrderSide.SELL, 0.1))
            self.submit_order(self._limit(OrderSide.BUY))
            self.submit_order(self._stop(OrderSide.SELL, 78_000))
        elif self._quotes == 3:
            self.drafts = {
                "buy": self._market(OrderSide.BUY, 0.1),
                "reduce_only_buy": self._market(OrderSide.BUY, 0.1, reduce_only=True),
                "buy_stop": self._stop(OrderSide.BUY, 82_000),
                "sell_stop": self._stop(OrderSide.SELL, 79_000),
                "sell": self._market(OrderSide.SELL, 0.1),
                "reduce_only_sell": self._market(OrderSide.SELL, 0.1, reduce_only=True),
            }

    def _market(self, side: OrderSide, quantity: float, *, reduce_only: bool = False):
        return self.order_factory.market(
            instrument_id=_SPOT.id,
            order_side=side,
            quantity=_SPOT.make_qty(quantity),
            reduce_only=reduce_only,
        )

    def _stop(self, side: OrderSide, trigger: float):
        return self.order_factory.stop_market(
            instrument_id=_SPOT.id,
            order_side=side,
            quantity=_SPOT.make_qty(0.1),
            trigger_price=_SPOT.make_price(trigger),
        )

    def _limit(self, side: OrderSide):
        return self.order_factory.limit(
            instrument_id=_SPOT.id,
            order_side=side,
            quantity=_SPOT.make_qty(0.04),
            price=_SPOT.make_price(70_000),
        )


@pytest.fixture(scope="module")
def short():
    engine = BacktestEngine(
        BacktestEngineConfig(logging=LoggerConfig(bypass_logging=True), run_analysis=False)
    )
    engine.add_venue(
        _VENUE,
        OmsType.NETTING,
        AccountType.CASH,
        [Money.from_str("100000 USDT"), Money.from_str("0.3 BTC")],
    )
    engine.add_instrument(_SPOT)
    px = _SPOT.make_price(80_000)
    size = _SPOT.make_qty(10)
    engine.add_data(
        [QuoteTick(_SPOT.id, px, px, size, size, n * 10**9, n * 10**9) for n in (1, 2, 3, 4)]
    )
    strategy = _SellsWhatItNeverBought(StrategyConfig())
    engine.add_strategy(strategy)
    engine.run()
    positions = engine.cache.positions_open(instrument_id=_SPOT.id)
    assert len(positions) == 1 and positions[0].is_short, "precondition: the engine is short"
    assert len(engine.cache.orders_open(instrument_id=_SPOT.id)) == 2, "a buy and a stop rest"
    yield engine, strategy.drafts, positions[0]
    engine.dispose()


def _resting(engine, side: OrderSide):
    (order,) = [o for o in engine.cache.orders_open(instrument_id=_SPOT.id) if o.side == side]
    return order


class _Books:
    """The reservation store: it takes every reservation and has made none."""

    def has_order_reservation_sync(self, *_args) -> bool:
        return False

    def __getattr__(self, _name):
        return lambda *_args, **_kwargs: None


def _gate(cache, *, account_model: str = "spot"):
    refusals: list = []
    gate = RunnerSafetyOrderGate(
        boundary=RunnerReservationBoundary(
            store=_Books(),
            runtime_id=_RUNTIME,
            policy_id="policy-1",
            fallback_breaker=FallbackBreaker(
                FallbackBreakerConfig(
                    max_notional=Decimal("1000000"), max_drawdown_pct=Decimal("10")
                )
            ),
            trading_mode="testnet",
            semantics=NautilusCachedOrderSemantics(
                cache, account_model=account_model, venue="BINANCE"
            ),
        ),
        client_order_id_len_limit=None,
        on_refusal=refusals.append,
    )
    return gate, refusals


class _Cache:
    """The engine's cache, with another answer about the account."""

    def __init__(self, cache, account) -> None:
        self._cache = cache
        self._account = account

    def __getattr__(self, name):
        return getattr(self._cache, name)

    def account_for_venue(self, _venue):
        if isinstance(self._account, Exception):
            raise self._account
        return self._account


def test_a_close_does_not_go_out(short) -> None:
    engine, drafts, _position = short
    gate, refusals = _gate(engine.cache)
    sent: list = []

    assert gate.submit_order(lambda *a, **k: sent.append(a), drafts["reduce_only_buy"]) is False

    assert sent == []
    assert [refusal.reason_code for refusal in refusals] == [_REASON]


@pytest.mark.parametrize("draft", ["buy", "buy_stop", "sell", "sell_stop", "reduce_only_sell"])
def test_what_the_strategy_decides_goes_out(short, draft) -> None:
    engine, drafts, _position = short
    gate, refusals = _gate(engine.cache)
    sent: list = []

    assert gate.submit_order(lambda order, *a, **k: sent.append(order), drafts[draft]) is True
    assert sent == [drafts[draft]] and refusals == []


@pytest.mark.parametrize("account_model", ["spot", "margin"])
def test_a_buy_takes_up_notional_unless_the_short_can_be_real(short, account_model) -> None:
    """While the breaker is frozen only what reduces goes out, and here a buy does not."""
    engine, _drafts, position = short
    gate, refusals = _gate(engine.cache, account_model=account_model)
    gate._boundary.fallback_breaker.fail_closed("review_freeze")
    buy = _BuysAsTheHolder(position, _resting(engine, OrderSide.BUY))

    passed = gate.submit_order(lambda *a, **k: None, buy)

    filled = SimpleNamespace(client_order_id=_resting(engine, OrderSide.BUY).client_order_id)
    reduced = gate._boundary._semantics.event_is_risk_reducing(filled)
    assert reduced is (account_model == "margin")
    if account_model == "spot":
        assert passed is False
        assert [row.reason_code for row in refusals] == ["custos_runner_fallback_breaker_frozen"]
    else:
        assert passed is True and refusals == []


class _BuysAsTheHolder:
    """A plain buy of what the engine is short, from the strategy that holds it."""

    side = OrderSide.BUY
    is_reduce_only = is_quote_quantity = False
    client_order_id = "O-1"
    emulation_trigger = exec_algorithm_id = None

    def __init__(self, position, resting) -> None:
        self.instrument_id = position.instrument_id
        self.strategy_id = position.strategy_id
        self.quantity = _SPOT.make_qty(0.05)
        self.price = resting.price


def test_one_close_fails_a_whole_list(short) -> None:
    engine, drafts, _position = short
    gate, refusals = _gate(engine.cache)
    sent: list = []
    legs = SimpleNamespace(orders=[drafts["sell"], drafts["reduce_only_buy"]])

    assert gate.submit_order_list(lambda *a, **k: sent.append(a), legs) is False

    assert sent == []
    assert {refusal.reason_code for refusal in refusals} == {_REASON}


def test_the_engines_own_close_does_not_go_out(short) -> None:
    """It is built past the submit hook, as a reduce-only buy that a spot venue may take
    for an ordinary one."""
    engine, _drafts, position = short
    gate, refusals = _gate(engine.cache)
    sent: list = []

    gate.close_position(lambda *a, **k: sent.append(a), position)
    gate.close_all_positions(lambda *a, **k: sent.append(a), _SPOT.id)

    assert sent == []
    assert [refusal.reason_code for refusal in refusals] == [_REASON, _REASON]


@pytest.mark.parametrize("account", [None, RuntimeError("unreadable")])
def test_an_account_the_cache_cannot_show_is_taken_for_cash(short, account) -> None:
    engine, drafts, _position = short
    gate, refusals = _gate(_Cache(engine.cache, account))

    assert gate.submit_order(lambda *a, **k: None, drafts["reduce_only_buy"]) is False
    assert [refusal.reason_code for refusal in refusals] == [_REASON]


@pytest.mark.parametrize("which", ["margin_connector", "margin_account"])
def test_a_short_that_can_be_real_is_closed(short, which) -> None:
    engine, drafts, position = short
    if which == "margin_connector":
        gate, refusals = _gate(engine.cache, account_model="margin")
    else:
        margin = SimpleNamespace(account_type=AccountType.MARGIN)
        gate, refusals = _gate(_Cache(engine.cache, margin))
    sent: list = []

    assert (
        gate.submit_order(lambda order, *a, **k: sent.append(order), drafts["reduce_only_buy"])
        is True
    )
    gate.close_position(lambda *a, **k: sent.append(a), position)

    assert len(sent) == 2 and refusals == []


def test_a_cache_that_cannot_be_read_lets_no_native_close_out(short) -> None:
    engine, _drafts, position = short

    class _Unreadable(_Cache):
        def positions_open(self, instrument_id=None):
            raise RuntimeError("cache is unreadable")

    gate, refusals = _gate(_Unreadable(engine.cache, None))
    sent: list = []

    gate.close_position(lambda *a, **k: sent.append(a), position)

    assert sent == []
    assert [refusal.reason_code for refusal in refusals] == [
        "custos_runner_safety_boundary_unavailable"
    ]


def test_a_strategy_moves_its_stop_as_before(short) -> None:
    """Withdrawn and placed anew, or amended: that a stop is kept is said of the runner."""
    engine, drafts, _position = short
    gate, refusals = _gate(engine.cache)
    stop = _resting(engine, OrderSide.SELL)
    sent: list = []

    def take(*args, **_kwargs) -> None:
        sent.append(args[0])

    gate.modify_order(take, stop.client_order_id, None, None, _SPOT.make_price(79_000))
    gate.cancel(take, stop.client_order_id)
    assert gate.submit_order(take, drafts["sell_stop"]) is True

    assert sent == [stop.client_order_id, stop.client_order_id, drafts["sell_stop"]]
    assert refusals == []
