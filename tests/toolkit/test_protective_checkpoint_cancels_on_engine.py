"""Which cancels of slot stops the strategy itself lets out, on a real BacktestEngine.

Every cancel here goes through the strategy's own ``cancel_order``, ``cancel_orders``
or ``cancel_all_orders``: what is asserted is what reached NautilusTrader's own calls,
what the simulated venue still holds, and what the checkpoint file says. Two
instruments are traded where one's close must not let the other's stops go.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit.config import load_config  # noqa: E402
from custos_toolkit.signals.types import Signal  # noqa: E402
from custos_toolkit_nautilus.adapter.protective_checkpoint import (  # noqa: E402
    CHECKPOINT_NAME,
    write_checkpoint_file,
)
from custos_toolkit_nautilus.adapter.strategy_core import BlockReason  # noqa: E402
from custos_toolkit_nautilus.adapter.trading_config import (  # noqa: E402
    NautilusTradingStrategyConfig,
    build_nautilus_base_config,
)
from nautilus_trader.backtest import BacktestEngine  # noqa: E402
from nautilus_trader.model import (  # noqa: E402
    CryptoPerpetual,
    OrderSide,
    OrderType,
    StrategyId,
)

from tests.toolkit.test_protective_checkpoint_on_engine import (  # noqa: E402
    _BARS,
    _declared,
    _engine,
    _private,
    _read,
    _slot_stops,
    _venue_cancels,
    _writes_fail,
)
from tests.toolkit.test_protective_slots_on_engine import (  # noqa: E402
    _INSTRUMENT,
    _PRICES,
    _config,
    _enter,
    _exit,
    _market_data,
    _Scripted,
)

_ETH = CryptoPerpetual.from_dict(
    {
        **_INSTRUMENT.to_dict(),
        "id": "ETHUSDT-PERP.BINANCE",
        "raw_symbol": "ETHUSDT",
        "base_currency": "ETH",
    }
)


def _run(engine: BacktestEngine) -> None:
    try:
        engine.run()
    finally:
        engine.dispose()


def _status(s: _Scripted, order_id) -> str:
    return s.cache.order(order_id).status.name


def _marked(directory: Path, s: _Scripted, instrument=_INSTRUMENT) -> set[str]:
    """The orders the file says have a cancel requested."""
    section = _read(directory, s).section(str(instrument.id))
    assert section is not None
    return {
        o.order_id
        for o in (*section.orders, *section.intents, *section.guards)
        if o.cancel_requested
    }


def _resting_entry(s: _Scripted, side: OrderSide = OrderSide.BUY, price: str = "50"):
    """An order of the strategy's that is no slot's: a limit far from the market."""
    order = s.order_factory.limit(
        instrument_id=_INSTRUMENT.id,
        order_side=side,
        quantity=_INSTRUMENT.make_qty(1),
        price=_INSTRUMENT.make_price(Decimal(price)),
    )
    s.submit_order(order)
    return order.client_order_id


def _writes(s: _Scripted, *outcomes: bool) -> list[bool]:
    """The next writes succeed or fail in this order, every later one succeeds;
    returns what each attempt came to."""
    left = list(outcomes)
    seen: list[bool] = []

    def writer(directory, data: bytes) -> None:
        fine = left.pop(0) if left else True
        seen.append(fine)
        if not fine:
            raise OSError(28, "No space left on device")
        write_checkpoint_file(directory, data)

    s._checkpoint.writer = writer
    return seen


# ---- two instruments -----------------------------------------------------------------

PairScript = dict[tuple[str, int], Callable[["_Pairs", object, object], Signal | None]]


class _Pairs(_Scripted):
    """The scripted strategy on two instruments: each pair's bars are counted apart."""

    def __init__(self, config, script: PairScript, prices) -> None:
        super().__init__(config, {}, prices)
        self._pair_script = script
        self._bars: dict[str, int] = {}

    def calculate_signal(self, ctx, bar) -> Signal:
        index = self._bars.get(ctx.pair, -2) + 1
        self._bars[ctx.pair] = index
        action = self._pair_script.get((ctx.pair, index))
        signal = action(self, ctx, bar) if action is not None else None
        return signal or Signal.neutral(float(bar.close), pair=ctx.pair)


def _two_instruments(tmp_path: Path, directory: Path, script: PairScript) -> BacktestEngine:
    strategy = _Pairs(_config(tmp_path, pairs="BTC-USDT, ETH-USDT"), script, _PRICES)
    strategy.declare_run_environment("testnet")
    strategy.declare_checkpoint_directory(directory)
    strategy.declare_reconciliation_confirmed("binance_perpetual")
    engine = _engine(strategy)
    engine.add_instrument(_ETH)
    engine.add_data(_market_data(strategy, _BARS, pair="ETH-USDT", instrument=_ETH))
    return engine


def _reentering(s: _Scripted, during, then: Callable[[], None]) -> None:
    """Run ``then`` once, from inside the cancel of ``during`` or of its instrument, as
    an engine does that calls back before the cancel returns."""
    one, every = s._venue_cancel_order, s._venue_cancel_all_orders
    left = [then]

    def call_back() -> None:
        if left:
            left.pop()()

    def cancel_one(order, client_id, params) -> None:
        one(order, client_id, params)
        if getattr(order, "client_order_id", order) == during:
            call_back()

    def cancel_every(instrument_id, *rest) -> None:
        every(instrument_id, *rest)
        if instrument_id == during:
            call_back()

    s._venue_cancel_order = cancel_one
    s._venue_cancel_all_orders = cancel_every


def test_with_writes_failing_one_positions_close_lets_no_other_instruments_stop_go(
    tmp_path,
) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def close(s: _Pairs, ctx, bar) -> Signal | None:
        (btc,) = _slot_stops(s, ctx)
        (eth,) = _slot_stops(s, s._contexts[_ETH.id])
        _writes_fail(s)
        seen.update(btc=btc, eth=eth, reached=_venue_cancels(s))

        def then() -> None:
            s.cancel_order(eth)
            seen["after the call back"] = _status(s, eth)

        _reentering(s, btc, then)
        return _exit()(s, ctx, bar)

    engine = _two_instruments(
        tmp_path,
        directory,
        {
            ("BTC-USDT", 0): _enter("600"),
            ("ETH-USDT", 0): _enter("600"),
            ("BTC-USDT", 1): close,
        },
    )
    _run(engine)
    assert seen["btc"] in seen["reached"], "the cleanup's cancel went out and called back"
    assert seen["eth"] not in seen["reached"]
    assert seen["after the call back"] == "ACCEPTED"


def test_with_writes_failing_an_emergency_close_of_one_instrument_holds_the_others_cancel(
    tmp_path,
) -> None:
    """Each position's stops go with its own close: a call back during the first close
    cannot take the second position's stop before that position is being closed."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def close_all(s: _Pairs, _ctx, _bar) -> None:
        first, second = [p.instrument_id for p in s.cache.positions_open()]
        (other,) = _slot_stops(s, s._contexts[second])
        _writes_fail(s)
        reached = _venue_cancels(s)

        def then() -> None:
            before = list(reached)
            s.cancel_order(other)
            seen["by the call back"] = reached[len(before) :]

        _reentering(s, first, then)
        s.emergency_close()
        seen.update(reached=list(reached), closing=[first, second])

    engine = _two_instruments(
        tmp_path,
        directory,
        {
            ("BTC-USDT", 0): _enter("600"),
            ("ETH-USDT", 0): _enter("600"),
            ("ETH-USDT", 1): close_all,
        },
    )
    _run(engine)
    assert seen["by the call back"] == []
    assert seen["reached"] == seen["closing"], "each instrument's own close still cancels"


# ---- a shutdown's leave to cancel ------------------------------------------------------


@pytest.mark.parametrize("forgets_the_base", [False, True])
def test_a_reset_ends_a_flattening_shutdowns_leave_to_cancel(tmp_path, forgets_the_base) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []

    class _Resets(_Scripted):
        def on_reset(self) -> None:
            self._bar_index = -2
            if not forgets_the_base:
                super().on_reset()

    def first(s: _Scripted, _ctx, _bar) -> None:
        s.prepare_shutdown("flatten")
        s.close_all_positions_with_fallback(_INSTRUMENT.id)

    def second(s: _Scripted, ctx, _bar) -> None:
        ids = _slot_stops(s, ctx)
        _writes_fail(s)
        reached = _venue_cancels(s)
        for order_id in ids:
            s.cancel_order(order_id)
        seen.append((ids, list(reached)))

    strategy = _Resets(_config(tmp_path), {0: _enter("600"), 1: first}, _PRICES)
    strategy.declare_run_environment("testnet")
    strategy.declare_checkpoint_directory(directory)
    strategy.declare_reconciliation_confirmed("binance_perpetual")
    engine = _engine(strategy)
    try:
        engine.run()
        engine.reset()
        assert (strategy._shutdown_position_policy is None) is not forgets_the_base
        strategy.lift_block(BlockReason.MANUAL)  # the shutdown's pause, lifted by hand
        strategy._script = {0: _enter("600"), 1: second}
        engine.run()
    finally:
        engine.dispose()
    assert len(seen) == 1, "the second run is not still shutting down"
    ((ids, reached),) = seen
    assert ids
    assert reached == []


# ---- the strategy's own cancel calls ---------------------------------------------------


def test_with_writes_failing_a_cancel_of_all_leaves_the_slot_stop_resting(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []
    entries: list = []

    def cancel_all(s: _Scripted, ctx, _bar) -> None:
        (stop,) = _slot_stops(s, ctx)
        (entry,) = entries
        _writes_fail(s)
        reached = _venue_cancels(s)
        s.cancel_all_orders(ctx.instrument_id)
        seen.append((entry, list(reached), _status(s, stop), _status(s, entry)))

    script = {
        0: _enter("600"),
        1: lambda s, _ctx, _bar: entries.append(_resting_entry(s)),
        2: cancel_all,
    }
    strategy = _declared(tmp_path, directory, script)
    _run(_engine(strategy, [*_BARS, _BARS[-1]]))
    ((entry, reached, stop_status, entry_status),) = seen
    assert reached == [entry], "the bulk cancel did not go out, the entry's own did"
    assert (stop_status, entry_status) == ("ACCEPTED", "PENDING_CANCEL")


def test_with_writes_failing_a_batch_cancel_leaves_only_the_slot_stops_out(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []
    entries: list = []

    def place(s: _Scripted, _ctx, _bar) -> None:
        entries.extend([_resting_entry(s), _resting_entry(s, OrderSide.SELL, "150")])

    def cancel_several(s: _Scripted, ctx, _bar) -> None:
        (stop,) = _slot_stops(s, ctx)
        buy, sell = entries
        _writes_fail(s)
        s.cancel_orders([buy, stop, sell])
        seen.append([_status(s, order_id) for order_id in (buy, stop, sell)])

    script = {0: _enter("600"), 1: place, 2: cancel_several}
    strategy = _declared(tmp_path, directory, script)
    _run(_engine(strategy, [*_BARS, _BARS[-1]]))
    assert seen == [["PENDING_CANCEL", "ACCEPTED", "PENDING_CANCEL"]]


def test_a_batch_cancel_whose_writes_fail_for_one_stop_cancels_the_other(tmp_path) -> None:
    """Two slots' stops in one batch: each is judged by its own write."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []

    def cancel_both(s: _Scripted, ctx, _bar) -> None:
        ids = _slot_stops(s, ctx)
        by_slot = {ctx.protective_slots.owner_of(order_id): order_id for order_id in ids}
        order = [by_slot["position"], by_slot["addon"]]
        _writes(s, False, True)
        s.cancel_orders(order)
        seen.append((order, _marked(directory, s)))

    def look(s: _Scripted, _ctx, _bar) -> None:
        seen.append([_status(s, order_id) for order_id in seen[0][0]])

    bars = [("100", "100", "100", "100"), ("110", "110", "110", "110")]
    strategy = _declared(
        tmp_path,
        directory,
        {0: _enter("600"), 1: _enter("220", "addon"), 2: cancel_both, 3: look},
    )
    _run(_engine(strategy, [*bars, bars[-1], bars[-1], bars[-1]]))
    ((held, gone), marked), statuses = seen
    assert marked == {str(gone)} and str(held) not in marked
    assert statuses == ["ACCEPTED", "CANCELED"]


def test_a_cancel_of_one_side_marks_no_stop_of_the_other(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []

    def place(s: _Scripted, _ctx, _bar) -> None:
        seen.append(_resting_entry(s))

    def cancel_buys(s: _Scripted, ctx, _bar) -> None:
        s.cancel_all_orders(ctx.instrument_id, OrderSide.BUY)
        seen.append(_marked(directory, s))

    def look(s: _Scripted, ctx, _bar) -> None:
        seen.append((len(_slot_stops(s, ctx)), _status(s, seen[0]), _marked(directory, s)))

    script = {0: _enter("600"), 1: place, 2: cancel_buys, 3: look}
    strategy = _declared(tmp_path, directory, script)
    _run(_engine(strategy, [*_BARS, _BARS[-1], _BARS[-1]]))
    assert seen[1:] == [set(), (1, "CANCELED", set())]


@pytest.mark.parametrize("strategy_only", [True, False])
def test_with_writes_failing_a_cancel_of_all_reaches_another_strategys_order_only_if_asked(
    tmp_path, strategy_only
) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    (tmp_path / "other").mkdir()
    seen: dict = {}

    def place(s: _Scripted, _ctx, _bar) -> None:
        seen["other"] = _resting_entry(s)

    def cancel_all(s: _Scripted, ctx, _bar) -> None:
        _writes_fail(s)
        reached = _venue_cancels(s)
        s.cancel_all_orders(ctx.instrument_id, strategy_only=strategy_only)
        seen["reached"] = list(reached)

    strategy = _declared(tmp_path, directory, {0: _enter("600"), 1: cancel_all})
    _config(tmp_path / "other")
    other = _Scripted(
        NautilusTradingStrategyConfig(
            strategy_id=StrategyId("Other-001"),
            **build_nautilus_base_config(load_config(tmp_path / "other" / "config.yaml")),
        ),
        {0: place},
        _PRICES,
    )
    engine = _engine(strategy)
    engine.add_strategy(other)
    _run(engine)
    assert seen["reached"] == ([] if strategy_only else [seen["other"]])


def test_a_cancel_of_all_writes_ahead_a_slot_stop_the_emulator_holds(tmp_path) -> None:
    """The emulator's copy of a slot's stop is a slot order like any other. The cache
    names the stop as emulated here, which is all the strategy asks of it."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []

    def cancel_all(s: _Scripted, ctx, _bar) -> None:
        (stop,) = _slot_stops(s, ctx)
        order = s.cache.order(stop)
        cache = s.cache

        class _Emulating:
            def __getattr__(self, name: str):
                return getattr(cache, name)

            def orders_open(self, **_kw) -> list:
                return []

            def orders_emulated(self, **_kw) -> list:
                return [order]

        keeper = s._checkpoint
        real = type(s).cache
        type(s).cache = property(lambda _self: _Emulating())
        try:
            _writes_fail(s)
            held = s._slot_cancels_written(ctx.instrument_id, None, None, True, None)
            keeper.writer = write_checkpoint_file
            sent = s._slot_cancels_written(ctx.instrument_id, None, None, True, None)
        finally:
            type(s).cache = real
        seen.append((held, sent, str(stop), _marked(directory, s)))

    strategy = _declared(tmp_path, directory, {0: _enter("600"), 1: cancel_all})
    _run(_engine(strategy))
    ((held, sent, stop, marked),) = seen
    assert (held, sent) == (False, True)
    assert marked == {stop}


def test_an_emergency_close_that_fails_leaves_no_leave_to_cancel_behind(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []

    def close_then_cancel(s: _Scripted, ctx, _bar) -> None:
        (stop,) = _slot_stops(s, ctx)

        def broken(_position) -> None:
            raise RuntimeError("the close could not be sent")

        s._close_position_with_fallback = broken
        s._venue_cancel_all_orders = lambda *_a: None  # the stop stays, for what follows
        _writes_fail(s)
        reached = _venue_cancels(s)
        s.emergency_close()
        by_the_close = list(reached)
        s.cancel_order(stop)
        s.cancel_all_orders(ctx.instrument_id)
        s.cancel_orders([stop])
        seen.append((by_the_close, reached[len(by_the_close) :]))

    strategy = _declared(tmp_path, directory, {0: _enter("600"), 1: close_then_cancel})
    _run(_engine(strategy))
    assert seen == [([_INSTRUMENT.id], [])]


# ---- one write for one cancel ----------------------------------------------------------


def test_a_slots_cancel_is_written_once_and_sent_once(tmp_path) -> None:
    """The slots write a cancel ahead and the strategy lets it out on that write: a
    second write could only fail and leave a cancel on file that never went."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []

    def cancel(s: _Scripted, ctx, _bar) -> None:
        (stop,) = _slot_stops(s, ctx)
        reached = _venue_cancels(s)
        attempts = _writes(s, True, False)
        s._protective_stops._cancel(ctx, stop)
        seen.append((stop, list(reached), list(attempts), _marked(directory, s)))

    strategy = _declared(tmp_path, directory, {0: _enter("600"), 1: cancel})
    _run(_engine(strategy))
    ((stop, reached, attempts, marked),) = seen
    assert attempts == [True]
    assert reached == [stop] and marked == {str(stop)}


def test_the_stops_a_replacement_retires_are_written_once_and_all_go(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []

    def retire(s: _Scripted, ctx, _bar) -> None:
        ids = _slot_stops(s, ctx)
        reached = _venue_cancels(s)
        attempts = _writes(s, True, False)
        from custos_toolkit_nautilus.adapter.protective_slots import Replacement

        replacement = Replacement(
            incoming=ids[0], price=Decimal("95"), retiring=tuple(ids), started_ns=0
        )
        s._protective_stops._cancel_retiring(ctx, "position", replacement)
        seen.append((ids, list(reached), list(attempts), replacement.cancels_sent))

    bars = [("100", "100", "100", "100"), ("110", "110", "110", "110")]
    strategy = _declared(
        tmp_path, directory, {0: _enter("600"), 1: _enter("220", "addon"), 2: retire}
    )
    _run(_engine(strategy, [*bars, bars[-1], bars[-1]]))
    ((ids, reached, attempts, sent),) = seen
    assert len(ids) == 2
    assert reached == ids and attempts == [True] and sent == 1


def test_a_cancel_asked_again_is_written_again_and_held_back_if_it_cannot_be(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []

    def chase(s: _Scripted, ctx, _bar) -> None:
        (stop,) = _slot_stops(s, ctx)
        s._venue_cancel_order = lambda *_a: None  # lost on the way: the stop still rests
        reached = _venue_cancels(s)
        attempts = _writes(s, True, False, True)
        for _ in range(3):
            s._protective_stops._chase(ctx, stop)
        seen.append((stop, list(reached), list(attempts)))

    strategy = _declared(tmp_path, directory, {0: _enter("600"), 1: chase})
    _run(_engine(strategy))
    ((stop, reached, attempts),) = seen
    assert attempts == [True, False, True]
    assert reached == [stop, stop], "the attempt that could not be written did not go"


def test_a_written_cancel_lets_out_only_itself(tmp_path) -> None:
    """Called back from inside the cancel the slots wrote, the strategy cancels the same
    stop again: that is another cancel, and it needs its own write."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []

    def cancel(s: _Scripted, ctx, _bar) -> None:
        (stop,) = _slot_stops(s, ctx)
        reached = _venue_cancels(s)
        attempts = _writes(s, True, False)
        _reentering(s, stop, lambda: s.cancel_order(stop))
        s._protective_stops._cancel(ctx, stop)
        seen.append((stop, list(reached), list(attempts)))

    strategy = _declared(tmp_path, directory, {0: _enter("600"), 1: cancel})
    _run(_engine(strategy))
    ((stop, reached, attempts),) = seen
    assert attempts == [True, False]
    assert reached == [stop]


def test_a_reset_run_starts_with_the_checkpoint_of_its_own_events(tmp_path) -> None:
    """What the first run marked in memory and could not write does not reach the
    second run's file, and neither do the pauses it left."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []

    def fail(s: _Scripted, ctx, _bar) -> None:
        (stop,) = _slot_stops(s, ctx)
        _writes_fail(s)
        s.cancel_order(stop)
        seen.append(str(stop))

    strategy = _declared(tmp_path, directory, {0: _enter("600"), 1: fail})
    engine = _engine(strategy)
    try:
        engine.run()
        assert (BlockReason.PERSISTENCE_UNAVAILABLE, None) in strategy.block_reasons
        engine.reset()
        assert strategy.block_reasons == frozenset()
        keeper = strategy._checkpoint
        assert (keeper._pending, keeper._facts, keeper._cancelled) == ({}, {}, set())
        assert not keeper._write_failed and keeper._baseline is None
        keeper.writer = write_checkpoint_file
        strategy._script = {}
        engine.run()
        # The simulated venue lost the position with the reset, which nothing confirms.
        (section,) = _read(directory, strategy).sections
        assert section.state == "quarantined" and section.intents == ()
        assert [(o.order_id, o.cancel_requested) for o in section.orders] == [(seen[0], False)]
    finally:
        engine.dispose()
    assert (directory / CHECKPOINT_NAME).exists()


def test_a_quarantine_not_written_before_a_reset_holds_the_next_run(tmp_path) -> None:
    """Through the engine's own reset: the second run takes on nothing, and its start
    writes what the first one could not."""
    directory = _private(tmp_path.resolve() / "checkpoint")

    def fail_half_way(s: _Scripted, ctx, _bar) -> None:
        _writes_fail(s)
        ctx.protective_slots.take_sequence(0)
        raise RuntimeError("half way")

    strategy = _declared(tmp_path, directory, {0: _enter("600"), 1: fail_half_way}, confirmed=False)
    engine = _engine(strategy)
    held = frozenset({(BlockReason.QUARANTINED, str(_INSTRUMENT.id))})
    try:
        engine.run()
        assert _read(directory, strategy).sections[0].state != "quarantined"
        engine.reset()
        assert strategy.block_reasons == held
        strategy._checkpoint.writer = write_checkpoint_file
        strategy._bar_index = -2
        strategy._script = {0: _enter("600")}
        engine.run()
        assert strategy.block_reasons == held
        assert list(strategy.cache.orders()) == []
        assert _read(directory, strategy).sections[0].state == "quarantined"
    finally:
        engine.dispose()


def test_the_orders_asked_about_here_are_stops(tmp_path) -> None:
    """A guard on the file's own helpers: what they call a slot stop is one."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []

    def look(s: _Scripted, ctx, _bar) -> None:
        entry = _resting_entry(s)
        stops = _slot_stops(s, ctx)
        seen.append((entry in stops, [s.cache.order(o).order_type for o in stops]))

    strategy = _declared(tmp_path, directory, {0: _enter("600"), 1: look})
    _run(_engine(strategy))
    assert seen == [(False, [OrderType.STOP_MARKET])]
