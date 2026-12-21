"""Strategy-priced slot stops, run through a real BacktestEngine.

A scripted long-only strategy in ``sl_tp_mode: strategy`` opens a position, adds to
it for a part slot, and lets the market walk through the stops. What is asserted is
what the simulated venue holds and did: the orders resting for each slot, their
quantities, and the position left behind.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit.config import load_config  # noqa: E402
from custos_toolkit.signals.types import Signal, SignalDirection  # noqa: E402
from custos_toolkit_nautilus.adapter.coordinators.protective_stops import (  # noqa: E402
    SLOT_METADATA_KEY,
)
from custos_toolkit_nautilus.adapter.protective_slots import (  # noqa: E402
    POSITION_SLOT,
    StopAction,
    StopDecision,
)
from custos_toolkit_nautilus.adapter.trading_config import (  # noqa: E402
    NautilusTradingStrategyConfig,
    build_nautilus_base_config,
)
from custos_toolkit_nautilus.adapter.trading_strategy import (  # noqa: E402
    NautilusTradingStrategy,
)
from nautilus_trader.backtest import BacktestEngine  # noqa: E402
from nautilus_trader.config import BacktestEngineConfig, LoggerConfig  # noqa: E402
from nautilus_trader.model import (  # noqa: E402
    AccountType,
    AggressorSide,
    Bar,
    Currency,
    Money,
    OmsType,
    OrderType,
    Price,
    Quantity,
    QuoteTick,
    TradeId,
    TradeTick,
    Venue,
)
from nautilus_trader.testkit.providers import TestInstrumentProvider  # noqa: E402

_INSTRUMENT = TestInstrumentProvider.btcusdt_perp_binance()
_VENUE = Venue("BINANCE")
_USDT = Currency.from_str("USDT")
_HOUR_NS = 3_600_000_000_000

Script = dict[int, Callable[["_Scripted", object, Bar], Signal | None]]


def _config(
    directory,
    *,
    max_loss_pct: str = "0.2",
    direction: str = "long",
    connector: str = "binance_perpetual",
    pairs: str = "BTC-USDT",
) -> NautilusTradingStrategyConfig:
    (directory / "config.yaml").write_text(
        "strategy:\n"
        "  name: slots\n"
        "trading:\n"
        "  connector:\n"
        f"    value: {connector}\n"
        "  pairs:\n"
        f"    value: [{pairs}]\n"
        "  direction:\n"
        f"    value: {direction}\n"
        "  order_type:\n"
        "    value: market\n"
        "risk:\n"
        "  trade:\n"
        "    sl_tp_mode:\n"
        "      value: strategy\n"
        "    max_loss_pct:\n"
        f"      value: {max_loss_pct}\n"
        "    stop_loss:\n"
        "      method:\n"
        "        value: fixed\n"
        "    take_profit:\n"
        "      method:\n"
        "        value: fixed\n",
        encoding="utf-8",
    )
    return NautilusTradingStrategyConfig(
        **build_nautilus_base_config(load_config(directory / "config.yaml"))
    )


class _Scripted(NautilusTradingStrategy):
    """Returns the scripted signal for each bar and prices slots from a table."""

    def __new__(cls, config: NautilusTradingStrategyConfig, *_args: object):
        return super().__new__(cls, config)

    def __init__(
        self,
        config: NautilusTradingStrategyConfig,
        script: Script,
        prices: dict[str, Decimal | None],
    ) -> None:
        super().__init__(config)
        self._script = script
        self._prices = prices
        # The first bar only gives the simulated venue a market; script index 0 is the
        # second bar.
        self._bar_index = -2
        self.decisions: list[StopDecision] = []
        self.resting: dict = {}

    def on_strategy_start(self) -> None: ...

    def on_strategy_stop(self) -> None: ...

    def get_indicator_history(self) -> dict[str, object]:
        return {}

    def calculate_signal(self, ctx, bar: Bar) -> Signal:
        self._bar_index += 1
        action = self._script.get(self._bar_index)
        signal = action(self, ctx, bar) if action is not None else None
        return signal or Signal.neutral(float(bar.close), pair=ctx.pair)

    def protective_stop_price(self, ctx, slot: str, average_entry: Decimal) -> Decimal | None:
        return self._prices.get(slot)

    def on_post_bar(self, ctx, bar: Bar) -> None:
        # What rests after the last bar; stopping the engine cancels what is left.
        self.resting = {
            o.client_order_id: o.quantity.as_decimal()
            for o in self.cache.orders_open(instrument_id=ctx.instrument_id)
        }


def _enter(amount: str, slot: str | None = None):
    def act(_s, ctx, bar: Bar) -> Signal:
        metadata = {SLOT_METADATA_KEY: slot} if slot else {}
        return Signal(
            direction=SignalDirection.ENTER_LONG,
            price=Decimal(str(bar.close)),
            pair=ctx.pair,
            amount=Decimal(amount),
            metadata=metadata,
        )

    return act


def _protect(price: str, *, slot: str = POSITION_SLOT, loosen_reason: str | None = None):
    def act(s: _Scripted, ctx, _bar) -> None:
        s.decisions.append(s.protect(ctx, Decimal(price), slot=slot, loosen_reason=loosen_reason))
        return None

    return act


def _exit(amount: str | None = None):
    def act(_s, ctx, bar: Bar) -> Signal:
        return Signal(
            direction=SignalDirection.EXIT_LONG,
            price=Decimal(str(bar.close)),
            pair=ctx.pair,
            amount=Decimal(amount) if amount is not None else None,
        )

    return act


def _market_data(
    strategy: _Scripted,
    ohlc: list[tuple[str, str, str, str]],
    *,
    pair: str = "BTC-USDT",
    instrument=_INSTRUMENT,
) -> list:
    """Ticks walking each bar's open, high, low and close, then the bar itself.

    The simulated venue builds its market from ticks; the bar is what the strategy
    decides on, so it arrives after the prices it summarises.
    """
    bar_type = strategy._derive_bar_type_for_pair(pair)
    size = instrument.make_qty(1_000)
    data: list = []
    for i, (o, h, low, c) in enumerate([ohlc[0], *ohlc], start=1):
        ts = i * _HOUR_NS
        for step, px in enumerate((o, h, low, c)):
            price = instrument.make_price(Decimal(px))
            tick_ts = ts - (4 - step) * 1_000
            data.append(QuoteTick(instrument.id, price, price, size, size, tick_ts, tick_ts))
            data.append(
                TradeTick(
                    instrument.id,
                    price,
                    size,
                    AggressorSide.NO_AGGRESSOR,
                    TradeId(f"{i}-{step}"),
                    tick_ts,
                    tick_ts,
                )
            )
        data.append(
            Bar(
                bar_type,
                Price.from_str(o),
                Price.from_str(h),
                Price.from_str(low),
                Price.from_str(c),
                Quantity.from_int(1_000_000),
                ts,
                ts,
            )
        )
    return data


def _run(
    tmp_path,
    script: Script,
    prices,
    ohlc,
    *,
    max_loss_pct: str = "0.2",
    direction: str = "long",
    declared: bool = False,
):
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
    strategy = _Scripted(
        _config(tmp_path, max_loss_pct=max_loss_pct, direction=direction), script, prices
    )
    if declared:
        strategy.declare_run_environment("backtest", use_reduce_only=True)
    owned: dict[str, set] = {}
    engine.add_strategy(strategy)
    engine.add_data(_market_data(strategy, ohlc))

    # Record every order a slot ever owned: the slot forgets an order once it is
    # done, and the assertions are about what happened over the whole run.
    from custos_toolkit_nautilus.adapter import protective_slots as module

    original_attach = module.ProtectiveSlots.attach_order

    def recording_attach(self, name, order_id, quantity):
        owned.setdefault(name, set()).add(order_id)
        return original_attach(self, name, order_id, quantity)

    module.ProtectiveSlots.attach_order = recording_attach  # type: ignore[method-assign]
    try:
        engine.run()
    finally:
        module.ProtectiveSlots.attach_order = original_attach  # type: ignore[method-assign]
    return engine, strategy, owned


def _orders(engine: BacktestEngine, ids: set) -> list:
    return [o for o in engine.cache.orders() if o.client_order_id in ids]


def _net(engine: BacktestEngine) -> Decimal:
    position = next(iter(engine.cache.positions()), None)
    if position is None:
        return Decimal("0")
    return Decimal(str(position.signed_qty))


# Entry at 100 for 6 BTC; the position-wide stop at 90. At 110 an add of 2 BTC for
# the part slot "addon", whose stop is at 104.
_PRICES = {POSITION_SLOT: Decimal("90"), "addon": Decimal("104")}
_OPEN_AND_ADD: Script = {0: _enter("600"), 2: _enter("220", "addon")}


def test_the_first_fill_places_one_stop_covering_the_position(tmp_path) -> None:
    engine, strategy, owned = _run(
        tmp_path,
        {0: _enter("600")},
        _PRICES,
        [("100", "100", "100", "100"), ("100", "101", "99", "100"), ("100", "101", "99", "100")],
    )
    try:
        stops = _orders(engine, owned[POSITION_SLOT])
        assert len(stops) == 1
        assert strategy.resting == {stops[0].client_order_id: Decimal("6")}
        assert stops[0].trigger_price.as_decimal() == Decimal("90")
        assert stops[0].quantity.as_decimal() == Decimal("6")
        assert stops[0].is_reduce_only
    finally:
        engine.dispose()


def test_an_add_is_covered_without_a_second_position_stop_where_the_venue_resizes(
    tmp_path,
) -> None:
    engine, strategy, owned = _run(
        tmp_path,
        _OPEN_AND_ADD,
        _PRICES,
        [
            ("100", "100", "100", "100"),
            ("100", "106", "99", "105"),
            ("110", "110", "110", "110"),
            ("110", "111", "109", "110"),
        ],
    )
    try:
        position_stops = _orders(engine, owned[POSITION_SLOT])
        assert len(position_stops) == 1, "the simulated venue resized it; no delta lot"
        assert position_stops[0].quantity.as_decimal() == Decimal("8")
        part_stops = _orders(engine, owned["addon"])
        assert len(part_stops) == 1
        assert part_stops[0].quantity.as_decimal() == Decimal("2")
        assert part_stops[0].trigger_price.as_decimal() == Decimal("104")
        assert _net(engine) == Decimal("8")
        assert strategy._contexts[_INSTRUMENT.id].protective_slots.venue_enlargements == 0
    finally:
        engine.dispose()


def test_the_part_stop_triggers_first_and_the_position_stop_takes_the_rest(tmp_path) -> None:
    engine, strategy, owned = _run(
        tmp_path,
        _OPEN_AND_ADD,
        _PRICES,
        [
            ("100", "100", "100", "100"),
            ("100", "106", "99", "105"),
            ("110", "110", "110", "110"),
            ("110", "110", "103", "105"),  # through the part stop at 104 only
            ("105", "106", "104.5", "105"),
            ("105", "105", "89", "95"),  # through the position stop at 90
            ("95", "96", "94", "95"),
        ],
    )
    try:
        part = _orders(engine, owned["addon"])
        assert [o.filled_qty.as_decimal() for o in part] == [Decimal("2")]
        position_stops = _orders(engine, owned[POSITION_SLOT])
        assert sum(o.filled_qty.as_decimal() for o in position_stops) == Decimal("6")
        assert _net(engine) == 0
        assert not [o for o in engine.cache.orders_open()], "nothing is left resting"
        slots = strategy._contexts[_INSTRUMENT.id].protective_slots
        assert slots.parts == {}
        assert slots.order_ids() == []
    finally:
        engine.dispose()


def test_a_gap_through_both_stops_closes_the_position_and_no_more(tmp_path) -> None:
    engine, _strategy, _owned = _run(
        tmp_path,
        _OPEN_AND_ADD,
        _PRICES,
        [
            ("100", "100", "100", "100"),
            ("100", "106", "99", "105"),
            ("110", "110", "110", "110"),
            ("80", "81", "79", "80"),
            ("80", "81", "79", "80"),
        ],
    )
    try:
        assert _net(engine) == 0
        assert not engine.cache.orders_open()
    finally:
        engine.dispose()


def test_a_strategy_exit_cancels_every_slot_stop(tmp_path) -> None:
    engine, strategy, owned = _run(
        tmp_path,
        {**_OPEN_AND_ADD, 3: _exit()},
        _PRICES,
        [
            ("100", "100", "100", "100"),
            ("100", "106", "99", "105"),
            ("110", "110", "110", "110"),
            ("110", "111", "109", "110"),
            ("110", "111", "109", "110"),
        ],
    )
    try:
        assert _net(engine) == 0
        # Read on the last bar, before stopping the engine cancels whatever is left.
        assert strategy.resting == {}, "the exit itself took every slot stop down"
        for ids in owned.values():
            assert all(o.filled_qty.as_decimal() == 0 for o in _orders(engine, ids))
    finally:
        engine.dispose()


def test_a_partial_exit_with_a_part_stop_resting_is_counted_when_the_venue_enlarges_it(
    tmp_path,
) -> None:
    engine, strategy, owned = _run(
        tmp_path,
        {**_OPEN_AND_ADD, 3: _exit("330")},
        _PRICES,
        [
            ("100", "100", "100", "100"),
            ("100", "106", "99", "105"),
            ("110", "110", "110", "110"),
            ("110", "111", "109", "110"),
            ("110", "111", "109", "110"),
        ],
    )
    try:
        part = _orders(engine, owned["addon"])
        assert [o.quantity.as_decimal() for o in part] == [Decimal("5")]
        assert strategy._contexts[_INSTRUMENT.id].protective_slots.venue_enlargements == 1
    finally:
        engine.dispose()


def test_an_initial_stop_already_through_the_market_leaves_at_the_market(tmp_path) -> None:
    engine, _strategy, owned = _run(
        tmp_path,
        {0: _enter("600")},
        {POSITION_SLOT: Decimal("101")},
        [("100", "100", "100", "100"), ("100", "100", "100", "100"), ("100", "100", "100", "100")],
    )
    try:
        orders = _orders(engine, owned[POSITION_SLOT])
        assert [o.order_type for o in orders] == [OrderType.MARKET]
        assert orders[0].is_reduce_only
        assert _net(engine) == 0
    finally:
        engine.dispose()


def test_no_price_from_the_strategy_protects_at_the_bound(tmp_path) -> None:
    engine, _strategy, owned = _run(
        tmp_path,
        {0: _enter("600")},
        {},
        [("100", "100", "100", "100"), ("100", "101", "99", "100")],
    )
    try:
        stops = _orders(engine, owned[POSITION_SLOT])
        assert [o.trigger_price.as_decimal() for o in stops] == [Decimal("80")]
    finally:
        engine.dispose()


def test_a_price_looser_than_the_bound_is_held_to_it(tmp_path) -> None:
    engine, _strategy, owned = _run(
        tmp_path,
        {0: _enter("600")},
        {POSITION_SLOT: Decimal("50")},
        [("100", "100", "100", "100"), ("100", "101", "99", "100")],
    )
    try:
        stops = _orders(engine, owned[POSITION_SLOT])
        assert [o.trigger_price.as_decimal() for o in stops] == [Decimal("80")]
    finally:
        engine.dispose()


def test_requests_that_need_a_replacement_are_refused_and_leave_the_stop(tmp_path) -> None:
    engine, strategy, owned = _run(
        tmp_path,
        {0: _enter("600"), 1: _protect("95"), 2: _protect("85"), 3: _protect("90")},
        _PRICES,
        [("100", "100", "100", "100")] + [("100", "101", "99", "100")] * 4,
    )
    try:
        tighten, loosen, same = strategy.decisions
        assert tighten.action is StopAction.REFUSED
        assert "not available" in tighten.reason
        assert loosen.action is StopAction.REFUSED
        assert "looser" in loosen.reason
        assert same.action is StopAction.UNCHANGED
        stops = _orders(engine, owned[POSITION_SLOT])
        assert [o.trigger_price.as_decimal() for o in stops] == [Decimal("90")]
        assert stops[0].client_order_id in strategy.resting
    finally:
        engine.dispose()


def test_a_request_for_a_slot_with_nothing_in_it_is_refused(tmp_path) -> None:
    engine, strategy, _owned = _run(
        tmp_path,
        {0: _enter("600"), 1: _protect("100", slot="addon")},
        _PRICES,
        [("100", "100", "100", "100"), ("100", "101", "99", "100"), ("100", "101", "99", "100")],
    )
    try:
        (decision,) = strategy.decisions
        assert decision.action is StopAction.REFUSED
        assert "no open quantity" in decision.reason
    finally:
        engine.dispose()


def test_an_opposite_entry_does_not_reverse_the_position_in_one_order(tmp_path) -> None:
    def enter_short(_s, ctx, bar: Bar) -> Signal:
        return Signal(
            direction=SignalDirection.ENTER_SHORT,
            price=Decimal(str(bar.close)),
            pair=ctx.pair,
            amount=Decimal("600"),
        )

    engine, strategy, _owned = _run(
        tmp_path,
        {0: _enter("600"), 1: enter_short},
        _PRICES,
        [("100", "100", "100", "100"), ("100", "101", "99", "100"), ("100", "101", "99", "100")],
        direction="both",
    )
    try:
        markets = [o for o in engine.cache.orders() if o.order_type is OrderType.MARKET]
        assert len(markets) == 1, "only the long entry went out"
        assert len(strategy.resting) == 1, "the long's stop is still resting"
    finally:
        engine.dispose()


# ---- replacement where the run is declared ---------------------------------------


def test_on_a_declared_backtest_a_tighter_stop_replaces_the_old_one(tmp_path) -> None:
    engine, strategy, owned = _run(
        tmp_path,
        {0: _enter("600"), 1: _protect("95")},
        _PRICES,
        [("100", "100", "100", "100")] + [("100", "101", "99", "100")] * 3,
        declared=True,
    )
    try:
        (decision,) = strategy.decisions
        assert decision.action is StopAction.REPLACE
        old, new = sorted(_orders(engine, owned[POSITION_SLOT]), key=lambda o: o.ts_init)
        assert old.trigger_price.as_decimal() == Decimal("90")
        assert old.is_closed and old.filled_qty.as_decimal() == 0
        assert new.trigger_price.as_decimal() == Decimal("95")
        assert strategy.resting == {new.client_order_id: Decimal("6")}
        slots = strategy._contexts[_INSTRUMENT.id].protective_slots
        assert slots.position.stop_price == Decimal("95")
        assert slots.replacement(POSITION_SLOT) is None
    finally:
        engine.dispose()


def test_on_a_declared_backtest_the_replaced_stop_is_the_one_that_closes(tmp_path) -> None:
    engine, _strategy, owned = _run(
        tmp_path,
        {0: _enter("600"), 1: _protect("95")},
        _PRICES,
        [("100", "100", "100", "100")]
        + [("100", "101", "99", "100")] * 2
        + [("100", "100", "94", "95"), ("95", "96", "94", "95")],
        declared=True,
    )
    try:
        old, new = sorted(_orders(engine, owned[POSITION_SLOT]), key=lambda o: o.ts_init)
        assert old.filled_qty.as_decimal() == 0
        assert new.filled_qty.as_decimal() == Decimal("6")
        assert _net(engine) == 0
        assert not engine.cache.orders_open()
    finally:
        engine.dispose()


def test_on_a_declared_backtest_a_part_is_replaced_for_its_own_quantity(tmp_path) -> None:
    engine, strategy, owned = _run(
        tmp_path,
        {**_OPEN_AND_ADD, 3: _protect("106", slot="addon")},
        _PRICES,
        [
            ("100", "100", "100", "100"),
            ("100", "106", "99", "105"),
            ("110", "110", "110", "110"),
            ("110", "111", "109", "110"),
            ("110", "110", "105.5", "107"),  # through the replaced part stop at 106 only
            ("107", "108", "106.5", "107"),
        ],
        declared=True,
    )
    try:
        old, new = sorted(_orders(engine, owned["addon"]), key=lambda o: o.ts_init)
        assert old.trigger_price.as_decimal() == Decimal("104")
        assert old.filled_qty.as_decimal() == 0
        assert new.trigger_price.as_decimal() == Decimal("106")
        assert new.filled_qty.as_decimal() == Decimal("2")
        assert _net(engine) == Decimal("6")
        slots = strategy._contexts[_INSTRUMENT.id].protective_slots
        assert slots.parts == {}
        assert slots.over_reductions == 0
    finally:
        engine.dispose()


# ---- after a restart ---------------------------------------------------------------


def _restart_and_reclaim(s: _Scripted, ctx, _bar) -> None:
    """Forget every slot, the way a fresh process starts, and run the start-up
    recovery over the orders the venue holds. The engine's cache keeps the orders'
    tags; the reclaim reads only their ids, which the tag-free harness tests show."""
    from custos_toolkit_nautilus.adapter.protective_slots import ProtectiveSlots

    ctx.protective_slots = ProtectiveSlots()
    s._reconciler.recover_from_existing_positions()
    s.reclaimed = {
        slot.name: (slot.quantity, slot.stop_price) for slot in ctx.protective_slots.all_slots()
    }
    return None


def test_on_the_engine_a_restart_takes_the_slots_back_and_they_still_work(tmp_path) -> None:
    engine, strategy, owned = _run(
        tmp_path,
        {**_OPEN_AND_ADD, 3: _restart_and_reclaim, 4: _protect("106", slot="addon")},
        _PRICES,
        [
            ("100", "100", "100", "100"),
            ("100", "106", "99", "105"),
            ("110", "110", "110", "110"),
            ("110", "111", "109", "110"),
            ("110", "111", "109", "110"),
            ("110", "110", "105.5", "107"),  # through the replaced part stop at 106 only
            ("107", "108", "106.5", "107"),
        ],
        declared=True,
    )
    try:
        assert strategy.reclaimed == {
            POSITION_SLOT: (Decimal("8"), Decimal("90")),
            "addon": (Decimal("2"), Decimal("104")),
        }
        slots = strategy._contexts[_INSTRUMENT.id].protective_slots
        assert not slots.unreclaimed
        (decision,) = strategy.decisions
        assert decision.action is StopAction.REPLACE
        old, new = sorted(_orders(engine, owned["addon"]), key=lambda o: o.ts_init)
        assert old.trigger_price.as_decimal() == Decimal("104")
        assert old.filled_qty.as_decimal() == 0
        assert new.trigger_price.as_decimal() == Decimal("106")
        assert new.filled_qty.as_decimal() == Decimal("2")
        assert _net(engine) == Decimal("6")
        assert slots.parts == {}
        assert slots.over_reductions == 0
    finally:
        engine.dispose()


def test_on_the_engine_an_order_after_a_restart_never_takes_a_finished_orders_id(
    tmp_path,
) -> None:
    """The engine takes an order with an id it already holds and drops the old one, fill
    and all; an id used before the restart must not come back."""
    engine, _strategy, owned = _run(
        tmp_path,
        {**_OPEN_AND_ADD, 4: _restart_and_reclaim, 5: _enter("220", "addon")},
        _PRICES,
        [
            ("100", "100", "100", "100"),
            ("100", "106", "99", "105"),
            ("110", "110", "110", "110"),
            ("110", "110", "103", "105"),  # through the part stop at 104
            ("105", "106", "104.5", "105"),
            ("105", "106", "104.5", "105"),
            ("105", "106", "104.5", "105"),
        ],
        declared=True,
    )
    try:
        first, second = sorted(_orders(engine, owned["addon"]), key=lambda o: o.ts_init)
        assert first.client_order_id != second.client_order_id
        assert first.filled_qty.as_decimal() == Decimal("2"), "the first part's fill is kept"
        assert second.trigger_price.as_decimal() == Decimal("104")
    finally:
        engine.dispose()


def test_strategy_priced_stops_are_refused_on_a_spot_connector(tmp_path) -> None:
    with pytest.raises(ValueError, match="needs a margin account"):
        _config(tmp_path, connector="binance")
