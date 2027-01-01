from __future__ import annotations

import asyncio
from dataclasses import dataclass
from decimal import Decimal
from types import SimpleNamespace

from custos.core.engine_protocol import EngineStatus
from custos.core.engine_safety import EngineSafetySupervisor
from custos.core.fallback_breaker import FallbackBreaker, FallbackBreakerConfig
from custos.engines.nautilus import host as nautilus_host
from custos.engines.nautilus.host import NtTradingNodeHost
from custos.engines.nautilus.portfolio_snapshot import (
    NautilusPortfolioPosition,
    NautilusPortfolioSnapshot,
    NautilusPortfolioSnapshotProvider,
)


class _DecimalValue:
    def __init__(self, value: str) -> None:
        self._value = value

    def as_decimal(self) -> Decimal:
        return Decimal(self._value)

    def __str__(self) -> str:
        return self._value


class _InstrumentId:
    venue = "BINANCE"

    def __init__(self, value: str = "BTC-USDT.BINANCE") -> None:
        self._value = value

    def __str__(self) -> str:
        return self._value


class _Position:
    def __init__(self) -> None:
        self.instrument_id = _InstrumentId()
        self.quantity = _DecimalValue("2")
        # NautilusTrader reports the opening average only as a binary float.
        self.avg_px_open = 90.0
        self.settlement_currency = "USDT"
        self.is_short = False
        self.mark_arguments: list[object] = []

    def unrealized_pnl(self, mark_price: object) -> _DecimalValue:
        self.mark_arguments.append(mark_price)
        return _DecimalValue("20")


class _Cache:
    def __init__(self, *, mark_price: object | None) -> None:
        self.position = _Position()
        self._mark_price = mark_price

    def positions_open(self):
        return [self.position]

    def instrument_ids(self):
        return [self.position.instrument_id]

    def mark_price(self, instrument_id):
        return self._mark_price

    def price(self, instrument_id, price_type):
        return None

    def account_for_venue(self, venue):
        return SimpleNamespace(account_type="MARGIN")

    def orders_open(self):
        return []


class _Portfolio:
    def __init__(
        self,
        equities: dict | None = None,
        missing: tuple = (),
        *,
        clears_when_asked: bool = False,
    ) -> None:
        self._equities = equities if equities is not None else {"USDT": _DecimalValue("1000")}
        self._missing = missing
        self._clears_when_asked = clears_when_asked
        self.venues: list[object] = []
        # How many valuations had run at each read of the record.
        self.missing_reads: list[int] = []

    def equity(self, venue):
        """The valuation, and the thing that updates the missing-price record.

        Mirrors the engine: entries go in for positions it cannot price and come
        out once it can, which is why the record means nothing until this has run.
        """
        self.venues.append(venue)
        if self._clears_when_asked:
            self._missing = ()
        return self._equities

    def missing_price_instruments(self, venue):
        """What the last valuation found. It does not perform one."""
        self.missing_reads.append(len(self.venues))
        return self._missing


def _register(host, instance: str, *, cache=None, portfolio=None, strategies=()) -> None:
    """Register a deployment the way deploy does, without building a node.

    ``_active_nodes`` holds what the host captured before the run started, so a test
    that wants the host to answer about a deployment has to provide that rather than
    a node to reach through.
    """
    task: asyncio.Future = asyncio.get_event_loop().create_future()
    task.set_result(None)
    host._active_nodes[instance] = nautilus_host._NodeRuntime(
        node=None,
        task=task,
        handle=None,
        cache=cache if cache is not None else _EmptyCache(),
        portfolio=portfolio,
        strategies=tuple(strategies),
        reconciliation_enabled=False,
    )


class _EmptyCache:
    def positions_open(self, instrument_id=None):
        return []

    def orders_open(self, instrument_id=None):
        return []


class _Runtime:
    """What the host captures before the run and hands to the provider.

    2.0's run_async owns the node once it starts, so the cache and the portfolio
    are captured beforehand and the provider reads them from here rather than
    reaching through a node.
    """

    def __init__(self, *, mark_price: object | None, portfolio: _Portfolio | None = None) -> None:
        self.cache = _Cache(mark_price=mark_price)
        self.portfolio = portfolio or _Portfolio()


def test_provider_calls_unrealized_pnl_with_trusted_mark_without_conversion_syntax() -> None:
    mark = _DecimalValue("100")
    runtime = _Runtime(mark_price=mark)
    snapshot = NautilusPortfolioSnapshotProvider(price_type_mid="MID").snapshot(
        runtime,
        currency="USDT",
    )

    assert snapshot.reliable is True
    assert snapshot.equity == Decimal("1000")
    assert snapshot.open_notional == Decimal("200")
    assert snapshot.positions[0].unrealized_pnl == Decimal("20")
    assert runtime.cache.position.mark_arguments == [mark]


def test_a_real_mark_price_update_is_unwrapped_before_it_is_priced_with() -> None:
    """The cache's two price sources return different types, and only one is a price.

    Real testnet evidence, 2026-08-01: with a position open the breaker fail-closed on
    ``portfolio_snapshot_invalid:TypeError`` while ``mark_price_unavailable`` never
    appeared -- so a mark price *was* found, and using it is what threw.

    ``Cache.mark_price()`` returns a ``MarkPriceUpdate``; the fallback
    ``Cache.price(..., MID)`` returns a ``Price``. The snapshot treated both the same and
    handed the wrapper to ``Position.unrealized_pnl()``, which wants a ``Price``.

    The branch had never run: nothing in the tree subscribed mark prices until the fix
    for that landed, so the code always fell through to the ``Price`` branch. This test
    uses the **real** ``MarkPriceUpdate`` deliberately -- the previous fake returned a
    decimal-like object, which is to say it was shaped like the code's assumption rather
    than like NautilusTrader, and no amount of it passing could have found this.
    """
    import pytest

    pytest.importorskip("nautilus_trader")
    from nautilus_trader.model import InstrumentId, MarkPriceUpdate, Price

    price = Price.from_str("100.00")
    update = MarkPriceUpdate(
        instrument_id=InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
        value=price,
        ts_event=1,
        ts_init=1,
    )
    runtime = _Runtime(mark_price=update)

    snapshot = NautilusPortfolioSnapshotProvider(price_type_mid="MID").snapshot(
        runtime,
        currency="USDT",
    )

    assert snapshot.reliable is True, (
        f"snapshot came back unreliable: {snapshot.unreliable_reason} -- the mark price "
        "was found and then could not be used"
    )
    assert snapshot.positions[0].mark_price == Decimal("100.00")
    assert runtime.cache.position.mark_arguments == [price], (
        "the Price inside the update must be what prices the position, not the update itself"
    )


def test_missing_mark_or_equity_returns_typed_unreliable_snapshot() -> None:
    missing_mark = NautilusPortfolioSnapshotProvider(price_type_mid="MID").snapshot(
        _Runtime(mark_price=None),
        currency="USDT",
    )
    missing_equity = NautilusPortfolioSnapshotProvider(price_type_mid="MID").snapshot(
        _Runtime(mark_price=_DecimalValue("100"), portfolio=_Portfolio(equities={})),
        currency="USDT",
    )

    assert missing_mark.reliable is False
    assert missing_mark.unreliable_reason == "mark_price_unavailable:BTC-USDT.BINANCE"
    assert missing_equity.reliable is False
    assert missing_equity.unreliable_reason == "portfolio_equity_missing:USDT"


def test_the_valuation_runs_before_its_verdict_is_read() -> None:
    """`missing_price_instruments` reports the last valuation; `equity` performs one.

    Reading the record first answers with the previous round's finding — and the
    first round happens at startup, when reconciliation has handed over an open
    position and no price has arrived yet. Against the real engine that finding
    survived two minutes and 347 mark prices.
    """
    portfolio = _Portfolio(missing=("BTCUSDT-PERP.BINANCE",), clears_when_asked=True)

    snapshot = NautilusPortfolioSnapshotProvider(price_type_mid="MID").snapshot(
        _Runtime(mark_price=_DecimalValue("100"), portfolio=portfolio),
        currency="USDT",
    )

    assert portfolio.missing_reads, "the record was never read"
    assert portfolio.missing_reads[0] >= 1, (
        "the record was read before any valuation ran, so it answered with the "
        "finding from the round before this one"
    )
    assert snapshot.reliable is True, snapshot.unreliable_reason


def test_a_position_still_unpriced_after_valuation_fails_closed() -> None:
    """Running the valuation is not assuming it succeeded."""
    portfolio = _Portfolio(missing=("BTCUSDT-PERP.BINANCE",), clears_when_asked=False)

    snapshot = NautilusPortfolioSnapshotProvider(price_type_mid="MID").snapshot(
        _Runtime(mark_price=_DecimalValue("100"), portfolio=portfolio),
        currency="USDT",
    )

    assert portfolio.missing_reads[0] >= 1
    assert snapshot.reliable is False
    assert snapshot.unreliable_reason == "portfolio_prices_missing:BTCUSDT-PERP.BINANCE"


def test_a_missing_price_names_the_instrument_it_is_missing_for() -> None:
    """Three different problems arrive under one reason, and the name separates them.

    A feed that is down, a subscription that never landed, and a position held in
    an instrument nothing subscribed to all read as "prices missing". Which one it
    is, is the instrument — and without it the operator is left comparing an empty
    complaint against a running node.
    """
    snapshot = NautilusPortfolioSnapshotProvider(price_type_mid="MID").snapshot(
        _Runtime(
            mark_price=_DecimalValue("100"),
            portfolio=_Portfolio(missing=("BTCUSDT-PERP.BINANCE",)),
        ),
        currency="USDT",
    )

    assert snapshot.reliable is False
    assert snapshot.unreliable_reason == "portfolio_prices_missing:BTCUSDT-PERP.BINANCE"


def test_several_missing_prices_are_all_named_in_a_stable_order() -> None:
    """Several positions can go unpriced at once; all of them have to show.

    Three, not two: with two entries a reversal reads the same as a sort, so a
    pair cannot tell a stable order from an accidental one.
    """
    snapshot = NautilusPortfolioSnapshotProvider(price_type_mid="MID").snapshot(
        _Runtime(
            mark_price=_DecimalValue("100"),
            portfolio=_Portfolio(
                missing=(
                    "ETHUSDT-PERP.BINANCE",
                    "BTCUSDT-PERP.BINANCE",
                    "SOLUSDT-PERP.BINANCE",
                )
            ),
        ),
        currency="USDT",
    )

    assert snapshot.unreliable_reason == (
        "portfolio_prices_missing:BTCUSDT-PERP.BINANCE,ETHUSDT-PERP.BINANCE,SOLUSDT-PERP.BINANCE"
    )


@dataclass
class _RecordingProvider:
    value: NautilusPortfolioSnapshot

    def __post_init__(self) -> None:
        self.calls: list[str | None] = []

    def snapshot(
        self, runtime: object, *, currency: str | None = None
    ) -> NautilusPortfolioSnapshot:
        self.calls.append(currency)
        return self.value


async def test_host_status_breaker_inputs_and_runner_facts_share_one_provider() -> None:
    position = NautilusPortfolioPosition(
        instrument_id="BTC-USDT.BINANCE",
        settlement_currency="USDT",
        quantity=Decimal("2"),
        avg_px=Decimal("90"),
        mark_price=Decimal("100"),
        unrealized_pnl=Decimal("20"),
        notional=Decimal("200"),
    )
    snapshot = NautilusPortfolioSnapshot(
        venue="BINANCE",
        currency="USDT",
        equity=Decimal("1000"),
        positions=(position,),
        reliable=True,
        unreliable_reason=None,
    )
    provider = _RecordingProvider(snapshot)
    host = NtTradingNodeHost(
        tenant_id="tenant",
        runner_id="runner",
        portfolio_snapshot_provider=provider,
    )
    runtime = _Runtime(mark_price=_DecimalValue("100"))
    _register(host, "instance", cache=runtime.cache, portfolio=runtime.portfolio)
    host._runner_fact_contexts["instance"] = (object(), None)
    # deploy registers this beside the node; the guard paths read it so equity resolves
    # on an account that holds more than one currency.
    host._settlement_currencies["instance"] = "USDT"

    assert await host.get_open_notional("instance") == Decimal("200")
    assert (await host.get_positions("instance"))[0].unrealized_pnl == Decimal("20")
    status = await host.get_engine_status("instance")
    equity, rows = await host.runner_fact_risk_snapshot("instance", "USDT")

    assert status.reliable is True
    assert status.current_equity == Decimal("1000")
    assert equity == Decimal("1000")
    assert rows == [
        {
            "instrument": "BTC-USDT.BINANCE",
            "quantity": "2",
            "mark_price": "100",
            "currency": "USDT",
        }
    ]
    # All four declare the currency: the three guard paths take it from what deploy
    # registered, and the RunnerFact path takes it from its caller. None of them may
    # ask an account holding several currencies for "the" equity.
    assert provider.calls == ["USDT", "USDT", "USDT", "USDT"]


async def test_host_marks_inactive_or_unreliable_status_fail_closed() -> None:
    host = NtTradingNodeHost(tenant_id="tenant", runner_id="runner")
    inactive = await host.get_engine_status("missing")
    assert inactive.reliable is False
    assert inactive.unreliable_reason == "deployment_not_active"

    provider = _RecordingProvider(NautilusPortfolioSnapshot.unreliable("portfolio_equity_invalid"))
    host = NtTradingNodeHost(
        tenant_id="tenant",
        runner_id="runner",
        portfolio_snapshot_provider=provider,
    )
    _register(host, "instance")
    status = await host.get_engine_status("instance")
    assert status.phase == "degraded"
    assert status.reliable is False
    assert status.unreliable_reason == "portfolio_equity_invalid"


async def test_host_capital_basis_uses_strategy_sizing_and_durable_exposure() -> None:
    funds = {"USDT": SimpleNamespace(free=_DecimalValue("4463.27"))}
    account = SimpleNamespace(balances=lambda: funds)
    portfolio = SimpleNamespace(account=lambda venue: account if venue == "BINANCE" else None)
    strategy = SimpleNamespace(
        config=SimpleNamespace(
            position=SimpleNamespace(initial_capital=Decimal("10000"), capital_mode="compound")
        ),
        # The strategy uses a configured fallback for diagnostics. It must
        # never become an observation of cash at the venue.
        _get_actual_balance=lambda: Decimal("10000"),
        _get_effective_capital=lambda: Decimal("4463.27"),
    )

    class _Boundary:
        async def exposure_snapshot(self):
            return SimpleNamespace(
                reserved_notional=Decimal("7"),
                open_exposure=Decimal("443"),
                total_exposure=Decimal("450"),
                max_total_notional=Decimal("1000"),
                within_policy=True,
            )

    host = NtTradingNodeHost(tenant_id="tenant", runner_id="runner")
    _register(
        host, "instance", cache=_Cache(mark_price=100), portfolio=portfolio, strategies=(strategy,)
    )
    host._settlement_currencies["instance"] = "USDT"
    host._runner_safety_boundaries["instance"] = _Boundary()

    capital = await host.runner_fact_capital_snapshot("instance", "USDT")

    assert capital.venue_available == "4463.27"
    assert capital.strategy_sizing_basis == "4463.27"
    assert capital.configured_initial_capital == "10000"
    assert capital.capital_mode == "compound"
    assert capital.reserved_notional == "7"
    assert capital.open_exposure == "443"
    assert capital.total_exposure == "450"
    assert capital.max_total_notional == "1000"
    assert capital.within_policy is True

    for balances in (
        {},
        {"BTC": SimpleNamespace(free=_DecimalValue("1"))},
        {"USDT": SimpleNamespace(free=_DecimalValue("NaN"))},
        {"USDT": SimpleNamespace(free=_DecimalValue("-1"))},
    ):
        funds = balances
        missing = await host.runner_fact_capital_snapshot("instance", "USDT")
        assert missing.venue_available is None
        assert missing.strategy_sizing_basis is None
        assert missing.configured_initial_capital == "10000"
        assert missing.total_exposure == "450"

    funds = {"USDT": SimpleNamespace(free=_DecimalValue("0"))}
    strategy._get_effective_capital = lambda: Decimal(0)
    zero = await host.runner_fact_capital_snapshot("instance", "USDT")
    assert zero.venue_available == zero.strategy_sizing_basis == "0"

    funds = {
        "USDT": SimpleNamespace(
            free=SimpleNamespace(currency="BTC", as_decimal=lambda: Decimal("4"))
        )
    }
    assert (await host.runner_fact_capital_snapshot("instance", "USDT")).venue_available is None

    def unavailable(_venue):
        raise TimeoutError("account unavailable")

    portfolio.account = unavailable
    assert (await host.runner_fact_capital_snapshot("instance", "USDT")).venue_available is None

    funds = {"USDT": SimpleNamespace(free=_DecimalValue("123.45"))}
    portfolio.account = lambda _: account
    strategy._get_effective_capital = lambda: unavailable("BINANCE")
    partial = await host.runner_fact_capital_snapshot("instance", "USDT")
    assert partial.venue_available == "123.45"
    assert partial.strategy_sizing_basis is None

    strategy.config.position.capital_mode = "fixed_capital"
    strategy._get_effective_capital = lambda: Decimal("10000")
    portfolio.account = lambda _: None
    fixed = await host.runner_fact_capital_snapshot("instance", "USDT")
    assert fixed.venue_available is None
    assert fixed.strategy_sizing_basis == "10000"


class _SafetyEngine:
    def __init__(self, status: EngineStatus) -> None:
        self.status = status
        self.status_calls = 0
        self.flattened: list[tuple[str, str]] = []

    async def get_engine_status(self, deployment_instance_id: str) -> EngineStatus:
        self.status_calls += 1
        return self.status

    async def flatten_positions(self, deployment_instance_id: str, reason: str) -> None:
        self.flattened.append((deployment_instance_id, reason))


def _safety_breaker() -> FallbackBreaker:
    return FallbackBreaker(
        FallbackBreakerConfig(
            max_notional=Decimal("100"),
            max_drawdown_pct=Decimal("10"),
        )
    )


async def test_safety_tick_uses_one_status_snapshot_and_flattens_a_breach() -> None:
    engine = _SafetyEngine(
        EngineStatus(
            phase="running",
            position_count=1,
            order_count=0,
            open_notional=Decimal("101"),
            peak_equity=Decimal("1000"),
            current_equity=Decimal("1000"),
            drawdown_pct=Decimal("0"),
        )
    )
    supervisor = EngineSafetySupervisor(engine=engine, breaker=_safety_breaker())

    tick = await supervisor.evaluate_once("instance-1")

    assert engine.status_calls == 1
    assert tick.verdict.reason == "notional_breach"
    assert engine.flattened == [("instance-1", "notional_breach")]


async def test_safety_tick_fails_closed_on_an_unreliable_status() -> None:
    engine = _SafetyEngine(
        EngineStatus(
            phase="degraded",
            position_count=0,
            order_count=0,
            open_notional=Decimal("0"),
            peak_equity=Decimal("0"),
            current_equity=Decimal("0"),
            drawdown_pct=Decimal("0"),
            reliable=False,
            unreliable_reason="portfolio_equity_missing:USDT",
        )
    )
    supervisor = EngineSafetySupervisor(engine=engine, breaker=_safety_breaker())

    tick = await supervisor.evaluate_once("instance-2")

    assert tick.verdict.reason == "portfolio_equity_missing:USDT"
    assert supervisor.breaker.frozen is True
    assert engine.flattened == [("instance-2", "portfolio_equity_missing:USDT")]


# ---------------------------------------------------------------------------
# A funded account holds more than one currency, and equity has to say which one.
#
# Real evidence, 2026-07-30: a testnet account holding USDT + USDC + BTC with
# base_currency=None made every guard that does not declare a currency unreliable,
# the fallback breaker fail closed at startup, and the exposure guard latch. Funding
# the account in more currencies makes this worse, not better.
# ---------------------------------------------------------------------------


def _multi_currency_portfolio() -> _Portfolio:
    """What a funded futures account actually looks like."""
    return _Portfolio(
        equities={
            "USDT": _DecimalValue("4488.58845941"),
            "USDC": _DecimalValue("5000"),
            "BTC": _DecimalValue("0.01"),
        }
    )


def test_equity_is_ambiguous_on_a_multi_currency_account_when_none_is_declared() -> None:
    """The cause, pinned: with no currency asked for, more than one entry cannot resolve."""
    runtime = _Runtime(mark_price=_DecimalValue("100"), portfolio=_multi_currency_portfolio())

    snapshot = NautilusPortfolioSnapshotProvider(price_type_mid="MID").snapshot(runtime)

    assert snapshot.reliable is False
    assert snapshot.unreliable_reason == "portfolio_equity_ambiguous"


def test_declaring_the_currency_resolves_the_same_account() -> None:
    """Same account, same provider -- naming the currency is the whole difference."""
    runtime = _Runtime(mark_price=_DecimalValue("100"), portfolio=_multi_currency_portfolio())

    snapshot = NautilusPortfolioSnapshotProvider(price_type_mid="MID").snapshot(
        runtime, currency="USDT"
    )

    assert snapshot.reliable is True
    assert snapshot.equity == Decimal("4488.58845941")


async def test_the_guard_paths_stay_reliable_on_a_multi_currency_account() -> None:
    """get_open_notional / get_positions / get_engine_status must not go unreliable
    merely because the account is funded in several currencies.

    These three are what the notional cap, the snapshot publisher and the fallback
    breaker read, so an ambiguous answer here is what tripped the breaker at startup.
    """
    runtime = _Runtime(mark_price=_DecimalValue("100"), portfolio=_multi_currency_portfolio())
    host = NtTradingNodeHost(
        tenant_id="tenant",
        runner_id="runner",
        portfolio_snapshot_provider=NautilusPortfolioSnapshotProvider(price_type_mid="MID"),
    )
    _register(host, "instance", cache=runtime.cache, portfolio=runtime.portfolio)
    host._settlement_currencies["instance"] = "USDT"

    assert await host.get_open_notional("instance") == Decimal("200")
    assert len(await host.get_positions("instance")) == 1
    status = await host.get_engine_status("instance")

    assert status.reliable is True
    assert status.current_equity == Decimal("4488.58845941")


# ---------------------------------------------------------------------------
# Where the declared currency comes from: the spec's pairs, which are required and
# non-empty, so it is derivable even with no open position -- which is exactly the
# moment the startup guards need it.
# ---------------------------------------------------------------------------


def test_settlement_currency_is_derived_from_the_pairs() -> None:
    from custos.engines.nautilus.settlement import settlement_currency_for_pairs

    assert settlement_currency_for_pairs(["BTC-USDT"]) == "USDT"
    assert settlement_currency_for_pairs(["BTC/USDT", "ETH-USDT"]) == "USDT"


def test_a_deployment_spanning_settlement_currencies_is_refused_by_name() -> None:
    """Equity has no single answer here, and the error must say that rather than
    borrow the word 'ambiguous', which already means something else in this code."""
    import pytest

    from custos.engines.nautilus.settlement import (
        SettlementCurrencyError,
        settlement_currency_for_pairs,
    )

    with pytest.raises(SettlementCurrencyError) as excinfo:
        settlement_currency_for_pairs(["BTC-USDT", "ETH-USDC"])

    message = str(excinfo.value)
    assert "settlement currenc" in message.lower()
    assert "ambiguous" not in message.lower()

    with pytest.raises(SettlementCurrencyError):
        settlement_currency_for_pairs([])


def _cash_runtime(balances, *, mark="9000", positions=True):
    runtime = _Runtime(
        mark_price=_DecimalValue(mark) if mark is not None else None,
        portfolio=_Portfolio(equities=balances),
    )
    runtime.cache.account_for_venue = lambda venue: SimpleNamespace(account_type="CASH")
    runtime.cache.instrument = lambda iid: SimpleNamespace(
        base_currency="BTC", quote_currency="USDT", instrument_class="SPOT"
    )
    if not positions:
        runtime.cache.positions_open = lambda: []
    return runtime


def test_cash_nav_counts_all_balances_once_without_adding_position_notional():
    runtime = _cash_runtime({"USDT": "1000", "BTC": "1"})
    snapshot = NautilusPortfolioSnapshotProvider().snapshot(runtime, "USDT")
    assert snapshot.reliable, snapshot.unreliable_reason
    assert snapshot.equity == Decimal("10000")
    breaker = FallbackBreaker(
        FallbackBreakerConfig(max_notional=Decimal("100000"), max_drawdown_pct=Decimal("10"))
    )
    breaker.evaluate(current_equity=Decimal("10000"), open_notional=Decimal("0"))
    assert not breaker.evaluate(
        current_equity=snapshot.equity, open_notional=snapshot.open_notional
    ).tripped


def test_cash_nav_values_inventory_even_without_strategy_positions():
    snapshot = NautilusPortfolioSnapshotProvider().snapshot(
        _cash_runtime({"BTC": "1"}, positions=False), "USDT"
    )
    assert snapshot.reliable, snapshot.unreliable_reason
    assert snapshot.equity == Decimal("9000")


def test_cash_nav_refuses_unpriced_nonzero_balance():
    snapshot = NautilusPortfolioSnapshotProvider().snapshot(
        _cash_runtime({"USDT": "1000", "BTC": "1"}, mark=None, positions=False), "USDT"
    )
    assert not snapshot.reliable


def test_cash_nav_ignores_zero_unpriced_balances():
    snapshot = NautilusPortfolioSnapshotProvider().snapshot(
        _cash_runtime({"USDT": "1000", "BTC": "0"}, mark=None, positions=False), "USDT"
    )
    assert snapshot.reliable, snapshot.unreliable_reason
    assert snapshot.equity == Decimal("1000")


def test_native_cash_portfolio_balances_are_converted_to_nav():
    import pytest

    pytest.importorskip("nautilus_trader")
    from nautilus_trader.backtest import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.model import (
        AccountType,
        Currency,
        CurrencyPair,
        InstrumentId,
        Money,
        OmsType,
        Price,
        PriceType,
        Quantity,
        QuoteTick,
        Symbol,
        Venue,
    )

    engine = BacktestEngine(BacktestEngineConfig(bypass_logging=True, run_analysis=False))
    instrument = CurrencyPair(
        InstrumentId.from_str("BTC-USDT.OKX"),
        Symbol("BTC-USDT"),
        Currency.from_str("BTC"),
        Currency.from_str("USDT"),
        2,
        6,
        Price.from_str("0.01"),
        Quantity.from_str("0.000001"),
        0,
        0,
    )
    try:
        engine.add_venue(
            Venue("OKX"),
            OmsType.NETTING,
            AccountType.CASH,
            [Money.from_str("1000 USDT"), Money.from_str("1 BTC")],
        )
        engine.add_instrument(instrument)
        engine.add_data(
            [
                QuoteTick(
                    instrument.id,
                    Price.from_str("9000.00"),
                    Price.from_str("9000.00"),
                    Quantity.from_str("1.000000"),
                    Quantity.from_str("1.000000"),
                    1,
                    1,
                )
            ]
        )
        engine.run()
        snapshot = NautilusPortfolioSnapshotProvider(price_type_mid=PriceType.MID).snapshot(
            engine, "USDT"
        )
        assert snapshot.reliable, snapshot.unreliable_reason
        assert snapshot.equity == Decimal("10000")
    finally:
        engine.dispose()


class _LastOnlyCache(_Cache):
    """A spot venue that publishes trades but no mark price and no book."""

    def __init__(self, *, last: object | None) -> None:
        super().__init__(mark_price=None)
        self._last = last

    def price(self, instrument_id, price_type):
        return self._last if price_type == "LAST" else None


def test_a_position_on_a_venue_without_mark_or_book_is_priced_from_its_last_trade() -> None:
    """A spot cache with no mark and no quote: SoDEX spot subscribed to trades alone.

    SoDEX spot publishes no mark price. It does have a book, but a strategy that
    subscribed to trades only has no quote to take a mid from. Measured on runner 0.5.1, 2026-09-29: the first fill on a SoDEX spot profile
    tripped the fallback breaker within four seconds and the runner stopped the
    deployment, because every valuation path ended at mark or mid and neither
    ever arrives there. The last trade does.
    """
    runtime = _Runtime(mark_price=None)
    runtime.cache = _LastOnlyCache(last=_DecimalValue("100"))

    snapshot = NautilusPortfolioSnapshotProvider(
        price_type_mid="MID", price_type_last="LAST"
    ).snapshot(runtime, currency="USDT")

    assert snapshot.reliable is True, snapshot.unreliable_reason
    assert snapshot.positions[0].mark_price == Decimal("100")


def test_a_position_with_no_price_of_any_kind_still_fails_closed() -> None:
    runtime = _Runtime(mark_price=None)
    runtime.cache = _LastOnlyCache(last=None)

    snapshot = NautilusPortfolioSnapshotProvider(
        price_type_mid="MID", price_type_last="LAST"
    ).snapshot(runtime, currency="USDT")

    assert snapshot.reliable is False
    assert snapshot.unreliable_reason.startswith("mark_price_unavailable:")


def test_native_cash_portfolio_is_valued_from_trades_when_the_venue_quotes_nothing():
    """The SoDEX spot shape on a real engine: a cash account, trades, no quotes."""
    import pytest

    pytest.importorskip("nautilus_trader")
    from nautilus_trader.backtest import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.model import (
        AccountType,
        AggressorSide,
        Currency,
        CurrencyPair,
        InstrumentId,
        Money,
        OmsType,
        Price,
        PriceType,
        Quantity,
        Symbol,
        TradeId,
        TradeTick,
        Venue,
    )

    engine = BacktestEngine(BacktestEngineConfig(bypass_logging=True, run_analysis=False))
    instrument = CurrencyPair(
        InstrumentId.from_str("BTC-USDT.OKX"),
        Symbol("BTC-USDT"),
        Currency.from_str("BTC"),
        Currency.from_str("USDT"),
        2,
        6,
        Price.from_str("0.01"),
        Quantity.from_str("0.000001"),
        0,
        0,
    )
    try:
        engine.add_venue(
            Venue("OKX"),
            OmsType.NETTING,
            AccountType.CASH,
            [Money.from_str("1000 USDT"), Money.from_str("1 BTC")],
        )
        engine.add_instrument(instrument)
        engine.add_data(
            [
                TradeTick(
                    instrument.id,
                    Price.from_str("9000.00"),
                    Quantity.from_str("0.010000"),
                    AggressorSide.BUY,
                    TradeId("1"),
                    1,
                    1,
                )
            ]
        )
        engine.run()
        without_last = NautilusPortfolioSnapshotProvider(price_type_mid=PriceType.MID).snapshot(
            engine, "USDT"
        )
        assert not without_last.reliable, "the scenario must reproduce the unpriced balance"
        snapshot = NautilusPortfolioSnapshotProvider(
            price_type_mid=PriceType.MID, price_type_last=PriceType.LAST
        ).snapshot(engine, "USDT")
        assert snapshot.reliable, snapshot.unreliable_reason
        assert snapshot.equity == Decimal("10000")
    finally:
        engine.dispose()


def test_a_snapshot_keeps_the_oldest_price_watermark_it_valued_with() -> None:
    """A stop boundary needs the time of every price it used, not only the price."""
    import pytest

    pytest.importorskip("nautilus_trader")
    from nautilus_trader.model import InstrumentId, MarkPriceUpdate, Price

    update = MarkPriceUpdate(
        instrument_id=InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
        value=Price.from_str("100.00"),
        ts_event=1_790_000_000_000_000_000,
        ts_init=1_790_000_000_500_000_000,
    )

    snapshot = NautilusPortfolioSnapshotProvider(price_type_mid="MID").snapshot(
        _Runtime(mark_price=update), currency="USDT"
    )

    assert snapshot.reliable is True, snapshot.unreliable_reason
    assert snapshot.marks_oldest_ns == 1_790_000_000_000_000_000
    assert snapshot.price_watermarks_complete is True


def test_a_price_without_a_timestamp_leaves_the_watermark_incomplete() -> None:
    snapshot = NautilusPortfolioSnapshotProvider(price_type_mid="MID").snapshot(
        _Runtime(mark_price=_DecimalValue("100")), currency="USDT"
    )

    assert snapshot.reliable is True
    assert snapshot.price_watermarks_complete is False


def test_a_snapshot_with_no_price_inputs_has_no_watermark() -> None:
    runtime = _Runtime(mark_price=None)
    runtime.cache.positions_open = lambda: []  # type: ignore[method-assign]

    snapshot = NautilusPortfolioSnapshotProvider().snapshot(runtime, currency="USDT")

    assert snapshot.reliable is True, snapshot.unreliable_reason
    assert snapshot.marks_oldest_ns is None
    assert snapshot.price_watermarks_complete is True


def test_a_boundary_read_refuses_a_binary_float_at_its_source() -> None:
    runtime = _Runtime(
        mark_price=_DecimalValue("100"), portfolio=_Portfolio(equities={"USDT": 1000.1})
    )
    provider = NautilusPortfolioSnapshotProvider()

    lenient = provider.snapshot(runtime, currency="USDT")
    strict = provider.snapshot(runtime, currency="USDT", refuse_float=True)

    assert lenient.reliable is True
    assert strict.reliable is False
    assert strict.unreliable_reason == "portfolio_float_source"


def _type_class(value: object) -> str:
    """What matters about a portfolio input's type: binary float, flag, or neither."""
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, float):
        return "float"
    return "other"


def test_the_position_double_reports_each_input_with_the_engines_type_class() -> None:
    """The stand-in position must not be more exact than the position it stands in for.

    It once reported the opening average as a decimal while the engine reports a
    binary float, so every test passed while every stop that held a position failed
    its boundary read. This compares each input the double offers with the same input
    on a real position built from a real fill.
    """
    import pytest

    pytest.importorskip("nautilus_trader")
    from nautilus_trader.core import UUID4
    from nautilus_trader.model import (
        AccountId,
        ClientOrderId,
        Currency,
        LiquiditySide,
        Money,
        OrderFilled,
        OrderSide,
        OrderType,
        Position,
        PositionId,
        Price,
        Quantity,
        StrategyId,
        TradeId,
        TraderId,
        VenueOrderId,
    )
    from nautilus_trader.testkit.providers import TestInstrumentProvider

    instrument = TestInstrumentProvider.btcusdt_perp_binance()
    usdt = Currency.from_str("USDT")
    real = Position(
        instrument,
        OrderFilled(
            TraderId("TRADER-001"),
            StrategyId("S-001"),
            instrument.id,
            ClientOrderId("O-1"),
            VenueOrderId("V-1"),
            AccountId("BINANCE-001"),
            TradeId("E-1"),
            OrderSide.BUY,
            OrderType.MARKET,
            Quantity.from_str("0.002"),
            Price.from_str("90.0"),
            usdt,
            LiquiditySide.TAKER,
            UUID4(),
            1,
            1,
            False,
            PositionId("P-1"),
            Money.from_str("0 USDT"),
        ),
    )
    double = _Position()
    mark = Price.from_str("100.0")

    offered = {
        name: value
        for name, value in vars(double).items()
        if name not in {"instrument_id", "mark_arguments"}
    }
    assert "avg_px_open" in offered, "the double no longer offers the input this guards"
    mismatched = {
        name: (_type_class(value), _type_class(getattr(real, name)))
        for name, value in offered.items()
        if _type_class(value) != _type_class(getattr(real, name))
    }
    pnl = (_type_class(double.unrealized_pnl(mark)), _type_class(real.unrealized_pnl(mark)))
    if pnl[0] != pnl[1]:
        mismatched["unrealized_pnl()"] = pnl

    assert mismatched == {}, f"double vs engine type class: {mismatched}"


def test_a_boundary_read_leaves_out_the_average_the_engine_reports_as_a_float() -> None:
    """The opening average is where the engine's float really is, and the boundary skips it.

    The terminal valuation carries quantity, mark and equity; it has no use for the
    average. A periodic read still converts it for the valuation checkpoint.
    """
    runtime = _Runtime(mark_price=_DecimalValue("100"))
    position = runtime.cache.position
    assert type(position.avg_px_open) is float

    provider = NautilusPortfolioSnapshotProvider()
    boundary = provider.snapshot(runtime, currency="USDT", refuse_float=True)

    assert boundary.reliable is True, boundary.unreliable_reason
    assert boundary.runner_fact_rows() == [
        {"instrument": "BTC-USDT.BINANCE", "quantity": "2", "mark_price": "100", "currency": "USDT"}
    ]
    # Nor does it price the position's own PnL: that is computed from the same average.
    assert position.mark_arguments == []

    periodic = provider.snapshot(runtime, currency="USDT")
    assert periodic.reliable is True, periodic.unreliable_reason
    assert periodic.valuation_rows()[0]["avg_entry_price"] == "90.0"


def test_a_boundary_read_still_refuses_a_float_in_what_it_does_read() -> None:
    """Skipping the average is not a licence: a float where the boundary reads is refused."""
    runtime = _Runtime(mark_price=_DecimalValue("100"))
    runtime.cache.position.quantity = 2.0

    boundary = NautilusPortfolioSnapshotProvider().snapshot(
        runtime, currency="USDT", refuse_float=True
    )

    assert boundary.reliable is False
    assert boundary.unreliable_reason == "portfolio_float_source"


def test_a_position_read_without_its_cost_basis_cannot_be_reported_with_one() -> None:
    """A boundary read leaves the cost basis out; no consumer may turn that into zero."""
    import pytest

    runtime = _Runtime(mark_price=_DecimalValue("100"))
    boundary = NautilusPortfolioSnapshotProvider().snapshot(
        runtime, currency="USDT", refuse_float=True
    )
    assert boundary.reliable is True, boundary.unreliable_reason
    (position,) = boundary.positions
    assert position.avg_px is None and position.unrealized_pnl is None

    with pytest.raises(ValueError, match="without its cost basis"):
        boundary.engine_positions()
    with pytest.raises(ValueError, match="without its cost basis"):
        boundary.valuation_rows()
