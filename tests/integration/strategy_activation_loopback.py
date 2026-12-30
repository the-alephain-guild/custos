"""Local release integration: assemble bytes as a registry would, then let the
normal loader verify and activate them. No real exchange or publication."""

from __future__ import annotations

import hashlib
import os
from decimal import Decimal
from pathlib import Path

from custos.core.toolkit_identity import (
    build_identity_of_prepared,
    judge,
    observe_runtime_toolkit_identity,
)
from custos.engines.nautilus.runtime_loader import NautilusRuntimeEntryPointLoaderV1
from tests.integration.runner_daemon_lifecycle_process import (
    _build_acceptance_strategy_release_runtime,
)

WORKFLOW = (
    "https://github.com/the-alephain-guild/custos/.github/workflows/"
    "publish-strategy-release.yml@refs/tags/v0.8.0"
)


async def activate(store, client, verified, home):
    import custos_toolkit
    import custos_toolkit_nautilus

    root = Path(os.environ["CUSTOS_LOCAL_CANDIDATE"]).resolve(strict=True)
    for module in (custos_toolkit, custos_toolkit_nautilus):
        assert Path(module.__file__).resolve().is_relative_to(root / "toolkit")
    identity = observe_runtime_toolkit_identity(root / "toolkit-identity.json")
    assert identity.trusted and identity.candidate_version == "0.1.0rc999999"
    blobs = home / "blobs" / "sha256"
    for name in (
        "strategy-release-statement-v1.json",
        "strategy_supertrend-2.1.1-py3-none-any.whl",
    ):
        content = (root / "layers" / name).read_bytes()
        (blobs / hashlib.sha256(content).hexdigest()).write_bytes(content)
    resolver, runtime = _build_acceptance_strategy_release_runtime(
        state_store=store,
        material_authority=client,
        material_root=home / "blobs",
        cache_root=home / "cache",
        quarantine_root=home / "quarantine",
        activation_root=home / "activation",
        workflow_identity=WORKFLOW,
    )
    material = await resolver.resolve(verified)
    prepared = await runtime.prepare(
        deployment_instance_id=verified.command.deployment_instance_id,
        release_authority=material.release_authority,
        release_statement_bytes=material.release_statement_bytes,
        detached_bundle_path=material.detached_bundle_path,
        member_paths=material.member_paths,
        verified_at=material.verified_at,
    )
    consistency = judge(build_identity_of_prepared(prepared), identity)
    assert consistency.consistent, consistency.summary()
    activated = await runtime.activate(prepared, loader=NautilusRuntimeEntryPointLoaderV1())
    strategy = activated.create_strategy()
    assert type(strategy).__name__ == "SuperTrendStrategy"
    print("Activated verified local SuperTrend wheel", flush=True)
    assert strategy.config.warmup.mode == "snapshot"
    compare_restart(activated.create_strategy, strategy)


def compare_restart(create, strategy):
    # Recreate the strategy from the same verified wheel. This comparison
    # concerns indicator state only, not recovery of venue accounts or fills.
    continuous, _ = exercise_strategy(strategy)
    before, saved = exercise_strategy(create(), end=90)
    assert saved and all(isinstance(v, bytes) for v in saved.values())
    after, _ = exercise_strategy(create(), start=90, snapshot=saved)
    assert len(after) == 90, len(after)
    assert len(continuous) == 167
    assert {point["direction"] for point in continuous} == {-1, 1}
    assert before + after == continuous
    print("SuperTrend resumed with identical indicator history", len(after), flush=True)


def exercise_strategy(strategy, start=0, end=180, snapshot=None):
    """A finite, in-memory venue receives generated prices only. Never emit
    a live started event for this separate engine exercise."""
    from nautilus_trader.backtest import BacktestEngine
    from nautilus_trader.config import BacktestEngineConfig, LoggerConfig
    from nautilus_trader.model import (
        AccountType,
        AggressorSide,
        Bar,
        Currency,
        Money,
        OmsType,
        QuoteTick,
        TradeId,
        TradeTick,
        Venue,
    )
    from nautilus_trader.testkit.providers import TestInstrumentProvider

    strategy.declare_run_environment("backtest", use_reduce_only=True)
    pair = "BTC-USDT"
    assert list(strategy.config.trading.pairs) == [pair]
    assert strategy.config.trading.connector == "binance_perpetual"
    assert strategy.config.trading.leverage == 3
    instrument = TestInstrumentProvider.btcusdt_perp_binance()
    bar_type = strategy._derive_bar_type_for_pair(pair)
    size = instrument.make_qty(1_000)
    usdt = Currency.from_str("USDT")
    engine = BacktestEngine(
        BacktestEngineConfig(logging=LoggerConfig(bypass_logging=True), run_analysis=False)
    )
    try:
        engine.add_venue(
            Venue("BINANCE"),
            OmsType.NETTING,
            AccountType.MARGIN,
            base_currency=usdt,
            starting_balances=[Money(10000, usdt)],
        )
        engine.add_instrument(instrument)
        engine.add_strategy(strategy)
        if snapshot is not None:
            strategy.on_load(snapshot)
        data = []
        for i in range(start, end):
            ts = 1735689600000000000 + (i + 1) * 60_000_000_000
            middle = Decimal(60000 + min(i, 180 - i) * 10)
            o, h, low, c = (instrument.make_price(middle + n) for n in (0, 8, -8, 2))
            for j, price in enumerate((o, h, low, c)):
                when = ts - (4 - j) * 1000
                data.append(QuoteTick(instrument.id, price, price, size, size, when, when))
                data.append(
                    TradeTick(
                        instrument.id,
                        price,
                        size,
                        AggressorSide.NO_AGGRESSOR,
                        TradeId(f"{i}-{j}"),
                        when,
                        when,
                    )
                )
            data.append(Bar(bar_type, o, h, low, c, size, ts, ts))
        engine.add_data(data)
        engine.run(streaming=True)
        assert strategy.is_running() and strategy.supertrend.initialized
        observations = list(strategy.get_indicator_history()["supertrend"]["points"])
        # The whole strategy starts reporting on bar 14, after the shared
        # indicators have warmed up. A restored instance must not warm up again.
        expected = [1735689600 + n * 60 for n in range(max(start + 1, 14), end + 1)]
        times = [point["time"] for point in observations]
        assert times == expected, (start, end, len(times), times[:1], times[-1:])
        saved = strategy.on_save()
        print(
            "Processed controlled bars",
            start,
            end,
            len(observations),
            "orders",
            len(engine.cache.orders()),
            "positions",
            len(engine.cache.positions_open()),
            flush=True,
        )
        engine.end()
        assert not strategy.is_running()
        print(
            "Replay ended with simulated open positions",
            len(engine.cache.positions_open()),
            "open orders",
            len(engine.cache.orders_open()),
            flush=True,
        )
        return observations, saved
    finally:
        engine.dispose()
