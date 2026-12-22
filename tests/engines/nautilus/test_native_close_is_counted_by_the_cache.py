"""A native close is counted against the position by the order it leaves in the cache.

NautilusTrader's ``close_position`` and ``close_all_positions`` build their order
without passing the strategy's ``submit_order``, so the gate never books it. The order
is in the cache when the call returns, still ``INITIALIZED``: the room the gate leaves
for a plain close has to come from the cache, or a plain close sent right after the
native one reads the whole position as still open and can open the other side.

Real NautilusTrader throughout: a margin account on a ``BacktestEngine``, a real long,
and the gate installed on the strategy the way the host installs it.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

import pytest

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
from nautilus_trader.trading import Strategy  # noqa: E402
from structlog.testing import capture_logs  # noqa: E402

from custos.core.fallback_breaker import FallbackBreaker, FallbackBreakerConfig  # noqa: E402
from custos.core.order_reservation_boundary import RunnerReservationBoundary  # noqa: E402
from custos.engines.nautilus.runner_safety import (  # noqa: E402
    NautilusCachedOrderSemantics,
    RunnerSafetyOrderGate,
    install_order_gate,
)

_PERP = TestInstrumentProvider.btcusdt_perp_binance()
_VENUE = Venue("BINANCE")
_USDT = Currency.from_str("USDT")
_INSTANCE = UUID("30000000-0000-4000-8000-000000000003")


class _Store:
    def __init__(self) -> None:
        self.reserved: list[str] = []

    def reserve_order_notional_sync(self, *, client_order_id, **_kwargs):
        self.reserved.append(client_order_id)

    def has_order_reservation_sync(self, *_args):
        return False

    def release_order_reservation_sync(self, **_kwargs): ...

    def record_order_fill_sync(self, **_kwargs): ...

    def record_position_reduction_sync(self, **_kwargs): ...

    def record_position_reduction_fifo_sync(self, **_kwargs): ...


class _Closes(Strategy):
    """Opens a long of one on each instrument, then runs ``plan`` on the fifth quote."""

    plan = None

    def on_start(self) -> None:
        self.n = 0
        self.seen: dict = {}
        self.subscribe_quotes(_PERP.id)

    def market(self, instrument, side, quantity: str, *, reduce_only=False):
        return self.order_factory.market(
            instrument_id=instrument.id,
            order_side=side,
            quantity=instrument.make_qty(Decimal(quantity)),
            time_in_force=TimeInForce.IOC,
            reduce_only=reduce_only,
        )

    def on_quote(self, tick) -> None:
        self.n += 1
        if self.n == 2:
            self.submit_order(self.market(_PERP, OrderSide.BUY, "1"))
        if self.n == 5 and type(self).plan is not None:
            type(self).plan(self)


def _run(plan, *, configure=None):
    engine = BacktestEngine(
        BacktestEngineConfig(logging=LoggerConfig(bypass_logging=True), run_analysis=False)
    )
    engine.add_venue(
        _VENUE,
        OmsType.NETTING,
        AccountType.MARGIN,
        base_currency=_USDT,
        starting_balances=[Money(1_000_000, _USDT)],
    )
    engine.add_instrument(_PERP)
    strategy = _Closes()
    type(strategy).plan = staticmethod(plan)
    breaker = FallbackBreaker(
        FallbackBreakerConfig(max_notional=Decimal("1000000"), max_drawdown_pct=Decimal("10"))
    )
    # Frozen: a plain close the gate cannot prove reduces is refused outright, which is
    # what makes the judgement visible here.
    breaker.fail_closed("review_freeze")
    semantics = NautilusCachedOrderSemantics(engine.cache)
    boundary = RunnerReservationBoundary(
        store=_Store(),
        runtime_id=_INSTANCE,
        policy_id=UUID("30000000-0000-4000-8000-000000000004"),
        fallback_breaker=breaker,
        trading_mode="testnet",
        semantics=semantics,
    )
    refusals: list = []
    gate = RunnerSafetyOrderGate(
        boundary=boundary, client_order_id_len_limit=None, on_refusal=refusals.append
    )
    engine.add_strategy(strategy)
    if configure is not None:
        configure(semantics, boundary)
    size = _PERP.make_qty(1_000)
    data = []
    for i in range(1, 9):
        ts = i * 1_000_000_000
        data.append(
            QuoteTick(_PERP.id, _PERP.make_price(100), _PERP.make_price(100), size, size, ts, ts)
        )
    engine.add_data(data)
    # Installed by the plan itself, so the opening buys pass as the case's setup.
    type(strategy).gate = gate
    engine.run()
    seen = dict(strategy.seen)
    engine.dispose()
    return seen, refusals, boundary


def _install(strategy) -> None:
    install_order_gate(strategy, type(strategy).gate)


def _plain(strategy, instrument, quantity="1"):
    return strategy.market(instrument, OrderSide.SELL, quantity)


def test_a_plain_close_after_a_native_close_finds_no_room_left() -> None:
    def plan(strategy):
        _install(strategy)
        (position,) = strategy.cache.positions_open(instrument_id=_PERP.id)
        strategy.close_position(position)
        strategy.seen["plain"] = strategy.submit_order(_plain(strategy, _PERP))
        strategy.seen["statuses"] = [
            str(order.status) for order in strategy.cache.orders(instrument_id=_PERP.id)
        ]

    seen, refusals, _boundary = _run(plan)
    assert "INITIALIZED" in " ".join(seen["statuses"]), "precondition: the close is in the cache"
    assert seen["plain"] is False
    assert [item.reason_code for item in refusals] == ["custos_runner_fallback_breaker_frozen"]


def test_the_all_positions_form_is_counted_per_instrument() -> None:
    def plan(strategy):
        _install(strategy)
        strategy.close_all_positions(_PERP.id)
        strategy.seen["perp"] = strategy.submit_order(_plain(strategy, _PERP))

    seen, _refusals, _boundary = _run(plan)
    # Another instrument is left alone: see the unit case below, which can hold two.
    assert seen["perp"] is False


def test_without_a_native_close_the_plain_close_fits() -> None:
    def plan(strategy):
        _install(strategy)
        strategy.seen["plain"] = strategy.submit_order(_plain(strategy, _PERP))

    seen, refusals, _boundary = _run(plan)
    assert seen["plain"] is True and refusals == []


@pytest.mark.parametrize("failure", ["before", "after"])
def test_a_native_close_that_cannot_be_seen_leaves_the_instrument_unprovable(failure) -> None:
    calls = {"n": 0}

    def configure(semantics, _boundary):
        original = semantics.instrument_order_ids

        def reading(instrument_id):
            calls["n"] += 1
            if (failure == "before" and calls["n"] == 1) or (
                failure == "after" and calls["n"] == 2
            ):
                raise RuntimeError("cache unavailable")
            return original(instrument_id)

        semantics.instrument_order_ids = reading

    def plan(strategy):
        _install(strategy)
        (position,) = strategy.cache.positions_open(instrument_id=_PERP.id)
        strategy.close_position(position)
        strategy.seen["plain-perp"] = strategy.submit_order(_plain(strategy, _PERP, "0.001"))

    with capture_logs() as events:
        seen, _refusals, _boundary = _run(plan, configure=configure)
    assert seen["plain-perp"] is False
    assert any(event["event"] == "runner_native_close_unaccounted" for event in events)


def test_a_native_close_that_raises_marks_the_instrument_and_reraises() -> None:
    from types import SimpleNamespace

    from tests import _retiring_order_gate as rog

    cache = rog.Cache()
    boundary = RunnerReservationBoundary(
        store=_Store(),
        runtime_id=_INSTANCE,
        policy_id=UUID("30000000-0000-4000-8000-000000000004"),
        fallback_breaker=FallbackBreaker(
            FallbackBreakerConfig(max_notional=Decimal("1000"), max_drawdown_pct=Decimal("10"))
        ),
        trading_mode="testnet",
        semantics=NautilusCachedOrderSemantics(cache),
    )
    gate = RunnerSafetyOrderGate(boundary=boundary, client_order_id_len_limit=None)

    def broken(*_args, **_kwargs):
        raise RuntimeError("native close failed")

    with pytest.raises(RuntimeError, match="native close failed"):
        gate.close_position(broken, SimpleNamespace(instrument_id=rog.INSTRUMENT))
    draft = rog.order("plain", quantity="1")
    assert not boundary._semantics.order_is_risk_reducing(  # noqa: SLF001
        draft, boundary.reduction_claims(rog.INSTRUMENT)
    )
    other = rog.order("other", quantity="1", instrument=rog.OTHER_INSTRUMENT)
    cache.hold("1", instrument=rog.OTHER_INSTRUMENT)
    assert boundary._semantics.order_is_risk_reducing(  # noqa: SLF001
        other, boundary.reduction_claims(rog.OTHER_INSTRUMENT)
    )
    # Neither a later fill nor another order ending lifts the mark during this run.
    boundary.on_order_event(rog.OrderCanceled("unrelated", "cancel"))
    assert not boundary._semantics.order_is_risk_reducing(  # noqa: SLF001
        draft, boundary.reduction_claims(rog.INSTRUMENT)
    )


def test_a_native_close_that_left_no_order_while_the_position_stays_is_unaccounted() -> None:
    from types import SimpleNamespace

    from tests import _retiring_order_gate as rog

    cache = rog.Cache()
    boundary = RunnerReservationBoundary(
        store=_Store(),
        runtime_id=_INSTANCE,
        policy_id=UUID("30000000-0000-4000-8000-000000000004"),
        fallback_breaker=FallbackBreaker(
            FallbackBreakerConfig(max_notional=Decimal("1000"), max_drawdown_pct=Decimal("10"))
        ),
        trading_mode="testnet",
        semantics=NautilusCachedOrderSemantics(cache),
    )
    gate = RunnerSafetyOrderGate(boundary=boundary, client_order_id_len_limit=None)
    with capture_logs() as events:
        gate.close_position(lambda *_a, **_k: None, SimpleNamespace(instrument_id=rog.INSTRUMENT))
    assert [
        event["reason_code"]
        for event in events
        if event["event"] == ("runner_native_close_unaccounted")
    ] == ["native_close_left_no_order"]
    assert not boundary._semantics.order_is_risk_reducing(  # noqa: SLF001
        rog.order("plain", quantity="1"), boundary.reduction_claims(rog.INSTRUMENT)
    )
