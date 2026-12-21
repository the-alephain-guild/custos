"""The slot checkpoint on a real BacktestEngine: when it may be declared, who holds its
directory, and what the engine's own events write.

The engine is a backtest; the strategy is told it runs on a testnet, which is what
lets it take a checkpoint directory at all. Nothing here depends on the venue
behaving like a testnet.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter.protective_checkpoint import (  # noqa: E402
    CHECKPOINT_NAME,
    CheckpointDirectoryError,
    CheckpointLock,
    CheckpointLocked,
    decode_checkpoint,
)
from custos_toolkit_nautilus.adapter.protective_order_ids import owner_token  # noqa: E402
from nautilus_trader.backtest import BacktestEngine  # noqa: E402
from nautilus_trader.config import BacktestEngineConfig, LoggerConfig  # noqa: E402
from nautilus_trader.model import AccountType, Money, OmsType  # noqa: E402

from tests.toolkit.test_protective_slots_on_engine import (  # noqa: E402
    _INSTRUMENT,
    _PRICES,
    _USDT,
    _VENUE,
    Script,
    _config,
    _enter,
    _market_data,
    _Scripted,
)

_BARS = [("100", "100", "100", "100"), ("100", "101", "99", "100"), ("100", "101", "99", "100")]


def _private(path: Path) -> Path:
    path.mkdir(mode=0o700)
    path.chmod(0o700)
    return path


def _strategy(tmp_path: Path, script: Script | None = None) -> _Scripted:
    return _Scripted(_config(tmp_path), script or {}, _PRICES)


def _engine(strategy: _Scripted, bars=_BARS) -> BacktestEngine:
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
    engine.add_instrument(_INSTRUMENT)
    engine.add_strategy(strategy)
    engine.add_data(_market_data(strategy, bars))
    return engine


def _declared(tmp_path: Path, directory: Path, script: Script | None = None) -> _Scripted:
    strategy = _strategy(tmp_path, script)
    strategy.declare_run_environment("testnet")
    strategy.declare_checkpoint_directory(directory)
    return strategy


def _read(directory: Path, strategy: _Scripted):
    strategy_id = str(strategy.strategy_id)
    return decode_checkpoint(
        (directory / CHECKPOINT_NAME).read_bytes(),
        strategy_id=strategy_id,
        owner=owner_token(strategy_id),
    )


# ---- declaring -----------------------------------------------------------------------


@pytest.mark.parametrize("environment", ["backtest", "sandbox"])
def test_a_backtest_or_sandbox_takes_no_checkpoint_directory(tmp_path, environment) -> None:
    strategy = _strategy(tmp_path)
    if environment == "backtest":
        strategy.declare_run_environment("backtest", use_reduce_only=True)
    else:
        strategy.declare_run_environment("sandbox")
    with pytest.raises(ValueError, match="testnet or live"):
        strategy.declare_checkpoint_directory(_private(tmp_path / "checkpoint"))


def test_without_a_run_declaration_no_checkpoint_directory_is_taken(tmp_path) -> None:
    with pytest.raises(ValueError, match="testnet or live"):
        _strategy(tmp_path).declare_checkpoint_directory(_private(tmp_path / "checkpoint"))


@pytest.mark.parametrize("environment", ["testnet", "live"])
def test_a_testnet_or_live_run_takes_a_private_directory(tmp_path, environment) -> None:
    strategy = _strategy(tmp_path)
    strategy.declare_run_environment(environment)
    directory = _private(tmp_path.resolve() / "checkpoint")
    strategy.declare_checkpoint_directory(directory)
    strategy.declare_checkpoint_directory(directory)
    assert strategy.checkpoint_directory == directory


def test_a_second_directory_is_refused(tmp_path) -> None:
    strategy = _strategy(tmp_path)
    strategy.declare_run_environment("testnet")
    strategy.declare_checkpoint_directory(_private(tmp_path.resolve() / "one"))
    with pytest.raises(RuntimeError, match="already declared"):
        strategy.declare_checkpoint_directory(_private(tmp_path.resolve() / "two"))


def test_a_directory_open_to_others_is_refused_at_declaration(tmp_path) -> None:
    strategy = _strategy(tmp_path)
    strategy.declare_run_environment("testnet")
    directory = _private(tmp_path.resolve() / "checkpoint")
    directory.chmod(0o777)
    with pytest.raises(CheckpointDirectoryError):
        strategy.declare_checkpoint_directory(directory)


def test_reconciliation_is_confirmed_only_for_a_venue_that_fails_its_start(tmp_path) -> None:
    strategy = _strategy(tmp_path)
    with pytest.raises(ValueError, match="does not fail a node's start"):
        strategy.declare_reconciliation_confirmed("okx")
    strategy.declare_reconciliation_confirmed("binance_perpetual")
    strategy.declare_reconciliation_confirmed("binance_perpetual")
    assert strategy.reconciliation_confirmed == "binance_perpetual"


def test_a_second_run_environment_is_refused(tmp_path) -> None:
    strategy = _strategy(tmp_path)
    strategy.declare_run_environment("testnet")
    strategy.declare_run_environment("testnet")
    with pytest.raises(RuntimeError, match="already declared"):
        strategy.declare_run_environment("live")


@pytest.mark.parametrize(
    "declare",
    [
        lambda s, _d: s.declare_run_environment("testnet"),
        lambda s, d: s.declare_checkpoint_directory(d),
        lambda s, _d: s.declare_reconciliation_confirmed("binance_perpetual"),
    ],
    ids=["run_environment", "checkpoint_directory", "reconciliation_confirmed"],
)
def test_nothing_is_declared_once_the_strategy_has_started(tmp_path, declare) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    refused: list[str] = []

    def late(s: _Scripted, _ctx, _bar) -> None:
        try:
            declare(s, directory)
        except RuntimeError as exc:
            refused.append(str(exc))

    strategy = _strategy(tmp_path, {0: late})
    engine = _engine(strategy)
    try:
        engine.run()
    finally:
        engine.dispose()
    assert len(refused) == 1 and "before the strategy starts" in refused[0]


# ---- the directory's lock ------------------------------------------------------------


def test_a_run_writes_its_checkpoint_and_holds_the_directory(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    held: list[bool] = []

    def probe(_s, _ctx, _bar) -> None:
        try:
            CheckpointLock.acquire(directory).release()
            held.append(False)
        except CheckpointLocked:
            held.append(True)

    strategy = _declared(tmp_path, directory, {0: _enter("600"), 1: probe})
    engine = _engine(strategy)
    try:
        engine.run()
        disk = _read(directory, strategy)
        (section,) = disk.sections
        assert section.instrument_id == str(_INSTRUMENT.id)
        assert held == [True]
    finally:
        engine.dispose()
    CheckpointLock.acquire(directory).release()


def test_a_second_writer_on_the_directory_refuses_to_start(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    other = CheckpointLock.acquire(directory)
    strategy = _declared(tmp_path, directory)
    engine = _engine(strategy)
    try:
        with pytest.raises(RuntimeError, match="held by another writer"):
            engine.run()
    finally:
        engine.dispose()
        other.release()
    assert not (directory / CHECKPOINT_NAME).exists()


def test_the_same_instance_built_again_takes_the_directory_after_the_first(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    first = _declared(tmp_path, directory, {0: _enter("600")})
    engine = _engine(first)
    engine.run()
    engine.dispose()
    written = _read(directory, first).write_sequence
    second = _declared(tmp_path, directory)
    engine = _engine(second)
    try:
        engine.run()
    finally:
        engine.dispose()
    assert _read(directory, second).write_sequence > written


def test_the_directory_is_checked_again_when_the_strategy_starts(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    strategy = _declared(tmp_path, directory)
    directory.chmod(0o777)  # opened to others after it was declared
    engine = _engine(strategy)
    try:
        with pytest.raises(RuntimeError, match="writable by group or others"):
            engine.run()
    finally:
        engine.dispose()
        directory.chmod(0o700)
    assert not (directory / CHECKPOINT_NAME).exists()


def test_a_start_that_fails_lets_go_of_the_directory(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")

    class _FailsToStart(_Scripted):
        def on_strategy_start(self) -> None:
            raise RuntimeError("an indicator could not be built")

    failing = _FailsToStart(_config(tmp_path), {}, _PRICES)
    failing.declare_run_environment("testnet")
    failing.declare_checkpoint_directory(directory)
    engine = _engine(failing)
    try:
        with pytest.raises(RuntimeError, match="an indicator could not be built"):
            engine.run()
        # Free at once, not only once the engine is disposed of.
        CheckpointLock.acquire(directory).release()
    finally:
        engine.dispose()
    retry = _declared(tmp_path, directory)
    engine = _engine(retry)
    try:
        engine.run()
    finally:
        engine.dispose()
    assert (directory / CHECKPOINT_NAME).exists()


# ---- what the engine's events write --------------------------------------------------


def test_an_entry_on_the_engine_writes_its_stop_and_its_cost(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []

    def read(s: _Scripted, _ctx, _bar) -> None:
        seen.append(_read(directory, s))

    strategy = _declared(tmp_path, directory, {0: _enter("600"), 1: read})
    engine = _engine(strategy)
    try:
        engine.run()
    finally:
        engine.dispose()
    (section,) = seen[0].sections
    assert section.state == "open"
    assert section.position is not None
    assert (section.position.side, section.position.quantity) == ("LONG", Decimal("6.000"))
    assert section.position.average == Decimal("100.0")
    assert [(o.slot, o.trigger_price, o.state) for o in section.orders] == [
        ("position", Decimal("90.0"), "live")
    ]
    assert section.intents == ()


def test_stopping_writes_the_cancel_of_every_slot_stop(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    strategy = _declared(tmp_path, directory, {0: _enter("600")})
    engine = _engine(strategy)
    try:
        engine.run()
        (section,) = _read(directory, strategy).sections
        assert section.orders and all(o.cancel_requested for o in section.orders)
    finally:
        engine.dispose()
