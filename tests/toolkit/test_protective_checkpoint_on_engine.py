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

from tests.toolkit._protective_harness import any_venue_measured  # noqa: E402,F401

# What a testnet or live run keeps, not whether this venue may take it.
pytestmark = pytest.mark.usefixtures("any_venue_measured")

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


def _engine(strategy: _Scripted, bars=_BARS, *, latency=None) -> BacktestEngine:
    engine = BacktestEngine(
        BacktestEngineConfig(logging=LoggerConfig(bypass_logging=True), run_analysis=False)
    )
    engine.add_venue(
        _VENUE,
        OmsType.NETTING,
        AccountType.MARGIN,
        base_currency=_USDT,
        starting_balances=[Money(1_000_000, _USDT)],
        latency_model=latency,
    )
    engine.add_instrument(_INSTRUMENT)
    engine.add_strategy(strategy)
    engine.add_data(_market_data(strategy, bars))
    return engine


def _declared(
    tmp_path: Path, directory: Path, script: Script | None = None, *, confirmed: bool = True
) -> _Scripted:
    strategy = _strategy(tmp_path, script)
    strategy.declare_run_environment("testnet")
    strategy.declare_checkpoint_directory(directory)
    if confirmed:
        strategy.declare_reconciliation_confirmed("binance_perpetual")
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


def _slot_stops(s: _Scripted, ctx) -> list:
    return [
        o.client_order_id
        for o in s.cache.orders_open(instrument_id=ctx.instrument_id)
        if s._checkpoint.is_slot_order(ctx, o.client_order_id)
    ]


def _writes_fail(s: _Scripted) -> None:
    def full(_directory, _data: bytes) -> None:
        raise OSError(28, "No space left on device")

    s._checkpoint.writer = full


def _venue_cancels(s: _Scripted) -> list:
    """Record what reaches NautilusTrader's own cancel calls from now on."""
    reached: list = []
    one, every = s._venue_cancel_order, s._venue_cancel_all_orders

    def cancel_one(order, client_id, params) -> None:
        reached.append(getattr(order, "client_order_id", order))
        one(order, client_id, params)

    def cancel_every(instrument_id, *rest) -> None:
        reached.append(instrument_id)
        every(instrument_id, *rest)

    s._venue_cancel_order = cancel_one
    s._venue_cancel_all_orders = cancel_every
    return reached


@pytest.mark.parametrize("policy", ["flatten", "preserve"])
def test_with_writes_failing_the_runners_cancel_goes_out_only_to_flatten(tmp_path, policy) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []

    def shut_down(s: _Scripted, ctx, _bar) -> None:
        ids = _slot_stops(s, ctx)
        _writes_fail(s)
        reached = _venue_cancels(s)
        s.prepare_shutdown(policy)
        for order_id in ids:  # as the runner cancels, by id
            s.cancel_order(order_id)
        seen.append((ids, list(reached)))

    strategy = _declared(tmp_path, directory, {0: _enter("600"), 1: shut_down})
    engine = _engine(strategy)
    try:
        engine.run()
    finally:
        engine.dispose()
    ((ids, reached),) = seen
    assert ids
    assert reached == (ids if policy == "flatten" else [])


def test_with_writes_failing_an_emergency_close_still_cancels_the_slot_stops(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []

    def close_all(s: _Scripted, ctx, _bar) -> None:
        assert _slot_stops(s, ctx)
        _writes_fail(s)
        reached = _venue_cancels(s)
        s.emergency_close()
        seen.append(list(reached))

    strategy = _declared(tmp_path, directory, {0: _enter("600"), 1: close_all})
    engine = _engine(strategy)
    try:
        engine.run()
    finally:
        engine.dispose()
    assert seen == [[_INSTRUMENT.id]]


def test_a_cancel_of_several_orders_writes_ahead_the_slot_stops_among_them(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []

    def cancel_several(s: _Scripted, ctx, _bar) -> None:
        ids = _slot_stops(s, ctx)
        s.cancel_orders(ids)
        (section,) = _read(directory, s).sections
        seen.append((ids, {o.order_id for o in section.orders if o.cancel_requested}))

    strategy = _declared(tmp_path, directory, {0: _enter("600"), 1: cancel_several})
    engine = _engine(strategy)
    try:
        engine.run()
    finally:
        engine.dispose()
    ((ids, marked),) = seen
    assert ids and {str(order_id) for order_id in ids} <= marked


def test_the_directory_stays_held_from_the_stop_until_the_strategy_is_disposed(
    tmp_path,
) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    strategy = _declared(tmp_path, directory, {0: _enter("600")})
    engine = _engine(strategy)
    try:
        engine.run()  # the run ends with the strategy stopped
        with pytest.raises(CheckpointLocked):
            CheckpointLock.acquire(directory)
    finally:
        engine.dispose()
    CheckpointLock.acquire(directory).release()


def test_a_reset_lets_go_of_the_directory_and_a_second_run_takes_it(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    strategy = _declared(tmp_path, directory, {0: _enter("600")})
    engine = _engine(strategy)
    try:
        engine.run()
        written = _read(directory, strategy).write_sequence
        engine.reset()
        CheckpointLock.acquire(directory).release()
        engine.run()
        assert _read(directory, strategy).write_sequence > written
    finally:
        engine.dispose()


def test_a_strategy_whose_own_reset_forgets_the_base_still_starts_again(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")

    class _OwnReset(_Scripted):
        def on_reset(self) -> None:
            self._bar_index = -2  # its own state only

    strategy = _OwnReset(_config(tmp_path), {0: _enter("600")}, _PRICES)
    strategy.declare_run_environment("testnet")
    strategy.declare_checkpoint_directory(directory)
    engine = _engine(strategy)
    try:
        engine.run()
        engine.reset()
        engine.run()
    finally:
        engine.dispose()
    CheckpointLock.acquire(directory).release()


def test_resume_while_running_lifts_the_pauses_it_may_and_the_strategy_decides_again(
    tmp_path,
) -> None:
    """A pause of the toolkit's leaves the engine running, and NautilusTrader refuses to
    resume a strategy that runs: the operator's ``resume()`` must work all the same."""
    from custos_toolkit_nautilus.adapter.strategy_core import BlockReason

    seen: list = []
    key = str(_INSTRUMENT.id)

    def paused_and_resumed(s: _Scripted, ctx, _bar) -> None:
        s.pause()
        s.pause(BlockReason.REJECTIONS, ctx.instrument_id)
        s.pause(BlockReason.QUARANTINED, ctx.instrument_id, "held")
        s.pause(BlockReason.PERSISTENCE_UNAVAILABLE)
        s.resume()
        seen.append((s.is_running(), s.block_reasons))
        s.lift_block(BlockReason.QUARANTINED, ctx.instrument_id)
        s.lift_block(BlockReason.PERSISTENCE_UNAVAILABLE)

    strategy = _strategy(
        tmp_path, {0: paused_and_resumed, 1: lambda *_a: seen.append("decided again")}
    )
    engine = _engine(strategy)
    try:
        engine.run()
    finally:
        engine.dispose()
    left = frozenset({(BlockReason.QUARANTINED, key), (BlockReason.PERSISTENCE_UNAVAILABLE, None)})
    assert seen == [(True, left), "decided again"]


@pytest.mark.parametrize("state", ["is_stopped", "is_degraded"])
def test_resume_of_a_stopped_strategy_resumes_the_engine_too(
    tmp_path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    from custos_toolkit_nautilus.adapter.strategy_core import BlockReason
    from nautilus_trader.trading import Strategy

    calls: list[frozenset] = []
    strategy = _strategy(tmp_path)
    strategy.pause()
    strategy.pause(BlockReason.QUARANTINED, _INSTRUMENT.id, "held")
    monkeypatch.setattr(Strategy, state, lambda _self: True)
    monkeypatch.setattr(Strategy, "resume", lambda s: calls.append(s.block_reasons))
    strategy.resume()
    assert len(calls) == 1, "the engine's own transition is asked for"
    assert strategy.block_reasons == frozenset({(BlockReason.QUARANTINED, str(_INSTRUMENT.id))})


def test_stopping_to_flatten_writes_the_cancel_of_every_slot_stop(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")

    def shut_down(s: _Scripted, _ctx, _bar) -> None:
        s.prepare_shutdown("flatten")

    strategy = _declared(tmp_path, directory, {0: _enter("600"), 1: shut_down})
    engine = _engine(strategy)
    try:
        engine.run()
        (section,) = _read(directory, strategy).sections
        assert section.orders and all(o.cancel_requested for o in section.orders)
    finally:
        engine.dispose()
