"""Local release integration: assemble bytes as a registry would, then let the
normal loader verify and activate them. No real exchange or publication."""

from __future__ import annotations

import hashlib
import json
import os
from contextvars import copy_context
from decimal import Decimal
from importlib.metadata import version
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

SOURCE_WORKFLOW = (
    "https://github.com/the-alephain-guild/custos/.github/workflows/"
    "publish-strategy-release.yml@refs/tags/v0.8.0"
)


def local_build(root: Path) -> tuple[str, str]:
    """Refuse a source-tree fallback in the packaged deployment drill."""
    descriptor = root / "local-runner.json"
    if not descriptor.exists():
        return SOURCE_WORKFLOW, "0.1.0rc999999"
    import custos_toolkit
    import custos_toolkit_nautilus

    import custos

    data = json.loads(descriptor.read_bytes())
    assert data["signed"] is False and data["published"] is False
    assert data["runner_version"] == version("custos-runner") == "0.9.0"
    assert Path(custos.__file__).resolve().is_relative_to(root / "runner")
    for module, name in [
        (custos_toolkit, "custos-strategy-toolkit"),
        (custos_toolkit_nautilus, "custos-strategy-toolkit-nautilus"),
    ]:
        assert Path(module.__file__).resolve().is_relative_to(root / "toolkit")
        assert version(name) == data["toolkit_version"]
    workflow = "https://github.com/the-alephain-guild/custos/.github/workflows/publish-strategy-release.yml@refs/tags/v0.9.0"
    assert data["target_workflow"] == workflow
    print(
        "Loaded isolated runner wheel",
        data["runner_version"],
        "and both toolkit wheels",
        data["toolkit_version"],
        flush=True,
    )
    return workflow, data["toolkit_version"]


async def load_artifact(store, client, verified, home):
    import custos_toolkit
    import custos_toolkit_nautilus

    root = Path(os.environ["CUSTOS_LOCAL_CANDIDATE"]).resolve(strict=True)
    for module in (custos_toolkit, custos_toolkit_nautilus):
        assert Path(module.__file__).resolve().is_relative_to(root / "toolkit")
    identity = observe_runtime_toolkit_identity(root / "toolkit-identity.json")
    workflow, toolkit = local_build(root)
    assert identity.trusted and identity.candidate_version == toolkit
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
        workflow_identity=workflow,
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
    return activated, identity


async def activate(store, client, verified, home):
    activated, _ = await load_artifact(store, client, verified, home)
    strategy = activated.create_strategy()
    assert type(strategy).__name__ == "SuperTrendStrategy"
    print("Activated verified local SuperTrend wheel", flush=True)
    assert strategy.config.warmup.mode == "snapshot"
    compare_restart(activated.create_strategy, strategy)


def compare_restart(create, strategy):
    # Recreate the strategy from the same verified wheel. This comparison
    # concerns indicator state only, not recovery of venue accounts or fills.
    continuous, _, account = exercise_strategy(strategy)
    before, saved, _ = exercise_strategy(create(), end=90)
    assert saved and all(isinstance(v, bytes) for v in saved.values())
    after, _, _ = exercise_strategy(create(), start=90, snapshot=saved)
    assert len(after) == 90, len(after)
    assert len(continuous) == 167
    assert {point["direction"] for point in continuous} == {-1, 1}
    assert before + after == continuous
    print("SuperTrend resumed with identical indicator history", len(after), flush=True)

    resumed, _, recovered = copy_context().run(exercise_strategy, create(), replace=create)
    assert resumed == continuous
    assert recovered == account
    print("Same-account replay matched all orders and balances", recovered[:4], flush=True)
    copy_context().run(exercise_strategy, create(), end=91, replace=create, gap=True)


def exercise_strategy(strategy, start=0, end=180, snapshot=None, *, replace=None, gap=False):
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

    from tests.integration.strategy_account_restart import (
        assert_flat,
        controller_config,
        final_account,
        replace_strategy,
    )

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
        BacktestEngineConfig(
            controller=controller_config() if replace else None,
            logging=LoggerConfig(bypass_logging=True),
            run_analysis=False,
        )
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
        boundary = None
        for i in range(start, end):
            if i == 90:
                boundary = len(data)
            ts = 1735689600000000000 + (i + 1) * 60_000_000_000
            middle = Decimal(60000 + min(i, 180 - i) * 10)
            o, h, low, c = (instrument.make_price(middle + n) for n in (0, 8, -8, 2))
            if gap and i == 90:
                o = low = instrument.make_price(58900)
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
        prefix = []
        if replace:
            # Split after 90 complete bars, before the reversal.
            assert boundary is not None
            engine.add_data(data[:boundary])
            engine.run(streaming=True)
            assert strategy.is_running()
            prefix = list(strategy.get_indicator_history()["supertrend"]["points"])
            strategy = replace_strategy(engine, strategy, replace, data[boundary], gap=gap)
            data = data[boundary + 1 :]
        engine.add_data(data)
        engine.run(streaming=True)
        assert strategy.is_running() and strategy.supertrend.initialized
        observations = prefix + list(strategy.get_indicator_history()["supertrend"]["points"])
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
        if gap:
            assert_flat(engine, strategy)
        account = final_account(engine) if start == 0 and end == 180 else None
        if account:
            strategy.prepare_shutdown("preserve")
        engine.end()
        if account:
            assert final_account(engine) == account
        assert not strategy.is_running()
        print(
            "Replay ended with simulated open positions",
            len(engine.cache.positions_open()),
            "open orders",
            len(engine.cache.orders_open()),
            flush=True,
        )
        return observations, saved, account
    finally:
        engine.dispose()
