"""A quarantined instrument on a real BacktestEngine: what the strategy's own calls let
through to the venue, how the quarantine ends, and a start that judges its checkpoint.

A quarantine pauses the strategy's decisions, so what happens to it afterwards is driven
from the bar's hygiene, which still runs. What is asserted is what reached
NautilusTrader's own calls, what the simulated venue holds and what the file says.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter.coordinators import (  # noqa: E402
    ProtectiveStopCoordinator,
)
from custos_toolkit_nautilus.adapter.orders import OrderTracker  # noqa: E402
from custos_toolkit_nautilus.adapter.protective_checkpoint import CHECKPOINT_NAME  # noqa: E402
from custos_toolkit_nautilus.adapter.protective_slots import (  # noqa: E402
    ProtectiveSlots,
    StopAction,
)
from custos_toolkit_nautilus.adapter.strategy_core import BlockReason  # noqa: E402
from nautilus_trader.backtest import BacktestEngine  # noqa: E402
from nautilus_trader.config import BacktestEngineConfig, LoggerConfig  # noqa: E402
from nautilus_trader.model import (  # noqa: E402
    AccountType,
    Currency,
    CurrencyPair,
    Money,
    OmsType,
    OrderSide,
)
from nautilus_trader.testkit.providers import TestInstrumentProvider  # noqa: E402

from tests.toolkit.test_protective_checkpoint_cancels_on_engine import (  # noqa: E402
    _marked,
    _resting_entry,
    _run,
    _status,
)
from tests.toolkit.test_protective_checkpoint_on_engine import (  # noqa: E402
    _BARS,
    _engine,
    _private,
    _read,
    _slot_stops,
    _venue_cancels,
)
from tests.toolkit.test_protective_slots_on_engine import (  # noqa: E402
    _INSTRUMENT,
    _PRICES,
    _USDT,
    _VENUE,
    Script,
    _config,
    _enter,
    _market_data,
    _protect,
    _Scripted,
)

D = Decimal
_KEY = str(_INSTRUMENT.id)
_QUARANTINED = (BlockReason.QUARANTINED, _KEY)
After = dict[int, Callable[["_Watched", object], None]]


class _Watched(_Scripted):
    """The scripted strategy, with a second script run after each bar's hygiene: it goes on
    while the strategy's decisions are paused. Its first bar is the one after the first."""

    def __init__(self, config, script: Script, prices, after: After) -> None:
        super().__init__(config, script, prices)
        self._after = after
        self._seen_bars = -2

    def _on_bar_risk_hygiene(self, bar) -> None:
        super()._on_bar_risk_hygiene(bar)
        self._seen_bars += 1
        action = self._after.get(self._seen_bars)
        if action is not None:
            (ctx,) = self._contexts.values()
            action(self, ctx)


def _watched(
    tmp_path: Path,
    directory: Path,
    script: Script,
    after: After,
    *,
    confirmed: bool = True,
) -> _Watched:
    strategy = _Watched(_config(tmp_path), script, _PRICES, after)
    strategy.declare_run_environment("testnet")
    strategy.declare_checkpoint_directory(directory)
    if confirmed:
        strategy.declare_reconciliation_confirmed("binance_perpetual")
    return strategy


def _fail_half_way(_s, ctx, _bar) -> None:
    """An event that changes the slot state and then fails: its instrument is quarantined."""
    ctx.protective_slots.take_sequence(0)
    raise RuntimeError("half way")


def _bars(count: int, last: tuple[str, str, str, str] | None = None) -> list:
    bars = [*_BARS, *([_BARS[-1]] * max(count - len(_BARS), 0))]
    return [*bars[:-1], last] if last is not None else bars


_ENTER_AND_FAIL: Script = {0: _enter("600"), 1: _fail_half_way}


def _section(directory: Path, s: _Scripted):
    section = _read(directory, s).section(_KEY)
    assert section is not None
    return section


def _calls(s: _Scripted) -> list:
    """Record what reaches NautilusTrader's own ``submit_order``: the order is in the
    cache once it was."""
    return [o.client_order_id for o in s.cache.orders()]


# ---- the boundary -----------------------------------------------------------------------


@pytest.mark.parametrize("call", ["submit_order", "submit_order_list"])
def test_an_order_for_a_quarantined_instrument_does_not_go_out(tmp_path, call) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []

    def submit(s: _Watched, _ctx) -> None:
        order = s.order_factory.limit(
            instrument_id=_INSTRUMENT.id,
            order_side=OrderSide.BUY,
            quantity=_INSTRUMENT.make_qty(1),
            price=_INSTRUMENT.make_price(D("50")),
        )
        before = _calls(s)
        answers = (
            [s.submit_order(order)]
            if call == "submit_order"
            else [s.submit_order_list([order]), s.submit_order_list(NS(orders=[order]))]
        )
        seen.append((set(answers), _calls(s) == before))

    strategy = _watched(tmp_path, directory, _ENTER_AND_FAIL, {2: submit})
    _run(_engine(strategy, _bars(4)))
    assert seen == [({False}, True)]


@pytest.mark.parametrize("call", ["modify_order", "modify_orders"])
@pytest.mark.parametrize("quarantined", [True, False])
def test_a_quarantined_instruments_stop_is_neither_moved_nor_made_smaller(
    tmp_path, call, quarantined
) -> None:
    """NautilusTrader's own change of a resting order reaches the venue past both calls that
    place and cancel. With nothing quarantined it still does."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def change(s: _Watched, ctx) -> None:
        (seen["stop"],) = _slot_stops(s, ctx)
        what = (seen["stop"], _INSTRUMENT.make_qty(1), None, _INSTRUMENT.make_price(D("70")))
        if call == "modify_order":
            s.modify_order(*what)
        else:
            s.modify_orders([what])

    def look(s: _Watched, _ctx) -> None:
        stop = s.cache.order(seen["stop"])
        seen["now"] = (stop.quantity.as_decimal(), stop.trigger_price.as_decimal())

    script = _ENTER_AND_FAIL if quarantined else {0: _enter("600")}
    strategy = _watched(tmp_path, directory, script, {2: change})
    strategy._after[2] = lambda s, ctx: (
        change(s, ctx),
        _later(s, 1000, "look", lambda: look(s, ctx)),
    )
    _run(_engine(strategy, _bars(5)))
    assert seen["now"] == ((D("6"), D("90.0")) if quarantined else (D("1"), D("70.0")))


def test_an_order_list_goes_out_when_nothing_is_quarantined(tmp_path) -> None:
    """The override hands on what it is given."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []

    def submit(s: _Watched, _ctx) -> None:
        orders = [
            s.order_factory.limit(
                instrument_id=_INSTRUMENT.id,
                order_side=OrderSide.BUY,
                quantity=_INSTRUMENT.make_qty(1),
                price=_INSTRUMENT.make_price(D(price)),
            )
            for price in ("50", "51")
        ]
        assert s.submit_order_list(orders) is None
        seen.extend(o.client_order_id for o in orders)

    def look(s: _Watched, _ctx) -> None:
        seen.append([_status(s, order_id) for order_id in seen[:2]])

    strategy = _watched(tmp_path, directory, {}, {0: submit, 1: look})
    _run(_engine(strategy))
    assert seen[2:] == [["ACCEPTED", "ACCEPTED"]]


def _resting_exit(s: _Scripted):
    """An order of the strategy's that is no slot's and only reduces: a take-profit."""
    order = s.order_factory.limit(
        instrument_id=_INSTRUMENT.id,
        order_side=OrderSide.SELL,
        quantity=_INSTRUMENT.make_qty(1),
        price=_INSTRUMENT.make_price(D("150")),
        reduce_only=True,
    )
    s.submit_order(order)
    return order.client_order_id


# How the cancel is asked for, and whether the entry is among what it names.
_CANCELS = {
    "one, the stop": (lambda s, o: s.cancel_order(o["stop"]), False),
    "one, the stop's id as an order": (
        lambda s, o: s.cancel_order(s.cache.order(o["stop"])),
        False,
    ),
    "one, the exit": (lambda s, o: s.cancel_order(o["exit"]), False),
    "one, the entry": (lambda s, o: s.cancel_order(o["entry"]), True),
    "several": (lambda s, o: s.cancel_orders([o["stop"], o["entry"], o["exit"]]), True),
    "all": (lambda s, _o: s.cancel_all_orders(_INSTRUMENT.id), True),
    "all buys": (lambda s, _o: s.cancel_all_orders(_INSTRUMENT.id, OrderSide.BUY), True),
    "all sells": (lambda s, _o: s.cancel_all_orders(_INSTRUMENT.id, OrderSide.SELL), False),
}


@pytest.mark.parametrize(("cancel", "entry_goes"), _CANCELS.values(), ids=_CANCELS)
def test_only_what_adds_risk_is_cancelled_on_a_quarantined_instrument(
    tmp_path, cancel, entry_goes
) -> None:
    """What only reduces stays, and the file does not say that it was asked to go."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def enter_and_rest(s: _Scripted, ctx, bar):
        seen["entry"] = _resting_entry(s)
        return _enter("600")(s, ctx, bar)

    def rest_an_exit_and_fail(s: _Scripted, ctx, bar) -> None:
        seen["exit"] = _resting_exit(s)
        _fail_half_way(s, ctx, bar)

    def ask(s: _Watched, ctx) -> None:
        (seen["stop"],) = _slot_stops(s, ctx)
        reached = _venue_cancels(s)
        before = (directory / CHECKPOINT_NAME).read_bytes()
        cancel(s, seen)
        seen["reached"] = list(reached)
        seen["unwritten"] = (directory / CHECKPOINT_NAME).read_bytes() == before

    def look(s: _Watched, _ctx) -> None:
        seen["status"] = [_status(s, seen[name]) for name in ("stop", "exit", "entry")]
        seen["marked"] = _marked(directory, s)

    strategy = _watched(
        tmp_path, directory, {0: enter_and_rest, 1: rest_an_exit_and_fail}, {2: ask, 3: look}
    )
    _run(_engine(strategy, _bars(5)))
    # A batch goes to the engine's own call, which is not recorded.
    assert set(seen["reached"]) <= {seen["entry"]} and seen["unwritten"]
    assert seen["status"] == ["ACCEPTED", "ACCEPTED", "CANCELED" if entry_goes else "ACCEPTED"]
    assert seen["marked"] == set()


def test_a_cancel_of_all_takes_an_entry_with_no_slot_order_beside_it(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def rest_and_fail(s: _Scripted, ctx, bar) -> None:
        seen["entry"] = _resting_entry(s)
        _fail_half_way(s, ctx, bar)

    def ask(s: _Watched, _ctx) -> None:
        reached = _venue_cancels(s)
        s.cancel_all_orders(_INSTRUMENT.id)
        seen["reached"] = list(reached)

    strategy = _watched(tmp_path, directory, {0: rest_and_fail}, {1: ask})
    _run(_engine(strategy, _bars(3)))
    assert seen["reached"] == [seen["entry"]]


# The pair as a cash account holds it, under the name the strategy's connector gives it:
# the mode refuses a spot connector, and what decides here is the account.
_SPOT = CurrencyPair.from_dict({**TestInstrumentProvider.btcusdt_binance().to_dict(), "id": _KEY})


@pytest.mark.parametrize("how", ["one by one", "several", "all"])
def test_on_a_cash_account_a_sell_is_what_only_reduces(tmp_path, how) -> None:
    """There no order carries the reduce-only flag: the stop and an exit are the
    strategy's own sells, and stay; the buy goes."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def limit(s: _Watched, side: OrderSide, price: str):
        order = s.order_factory.limit(
            instrument_id=_SPOT.id,
            order_side=side,
            quantity=_SPOT.make_qty(D("0.5")),
            price=_SPOT.make_price(D(price)),
        )
        s.submit_order(order)
        return order.client_order_id

    def rest_and_fail(s: _Watched, ctx, bar) -> None:
        seen["entry"] = limit(s, OrderSide.BUY, "50")
        seen["exit"] = limit(s, OrderSide.SELL, "150")
        _fail_half_way(s, ctx, bar)

    def ask(s: _Watched, ctx) -> None:
        # Told by whose sell it is, the stop covers the position: no guard beside it.
        seen["stops"] = _slot_stops(s, ctx)
        assert len(seen["stops"]) == 1
        assert not any(s.cache.order(o).is_reduce_only for o in seen["stops"])
        ids = [*seen["stops"], seen["exit"], seen["entry"]]
        if how == "one by one":
            for order_id in ids:
                s.cancel_order(order_id)
        elif how == "several":
            s.cancel_orders(ids)
        else:
            s.cancel_all_orders(ctx.instrument_id)

    def look(s: _Watched, _ctx) -> None:
        assert _QUARANTINED in s.block_reasons
        seen["kept"] = {_status(s, o) for o in (*seen["stops"], seen["exit"])}
        seen["entry's"] = _status(s, seen["entry"])

    strategy = _Watched(
        _config(tmp_path),
        {0: _enter("600"), 1: rest_and_fail},
        _PRICES,
        {2: ask, 3: look},
    )
    strategy.declare_run_environment("testnet")
    strategy.declare_checkpoint_directory(directory)
    _run(_cash_engine(strategy, _bars(5)))
    assert seen["stops"] and seen["kept"] == {"ACCEPTED"}
    assert seen["entry's"] == "CANCELED"


def test_on_a_cash_account_a_position_is_guarded_once(tmp_path) -> None:
    """The guard carries no reduce-only flag either, and is counted on every bar after."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []

    def lose_the_stop(s: _Watched, ctx) -> None:
        for order_id in _slot_stops(s, ctx):
            s._venue_cancel_order(order_id, None, None)

    def look(s: _Watched, ctx) -> None:
        guards = [s.cache.order(o) for o in _slot_stops(s, ctx)]
        seen.append([(o.quantity.as_decimal(), o.is_reduce_only) for o in guards])

    strategy = _watched(
        tmp_path, directory, _ENTER_AND_FAIL, {2: lose_the_stop, 4: look, 5: look, 7: look}
    )
    _run(_cash_engine(strategy, _bars(10)))
    assert seen == [[(D("6"), False)]] * 3


def _cash_engine(strategy: _Watched, bars: list) -> BacktestEngine:
    engine = BacktestEngine(
        BacktestEngineConfig(logging=LoggerConfig(bypass_logging=True), run_analysis=False)
    )
    engine.add_venue(
        _VENUE,
        OmsType.NETTING,
        AccountType.CASH,
        [Money(1_000_000, _USDT), Money(1_000, Currency.from_str("BTC"))],
    )
    engine.add_instrument(_SPOT)
    engine.add_strategy(strategy)
    engine.add_data(_market_data(strategy, bars, instrument=_SPOT))
    return engine


def test_with_nothing_quarantined_the_same_cancels_go_out(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: list = []

    def ask(s: _Watched, ctx) -> None:
        (stop,) = _slot_stops(s, ctx)
        s.cancel_order(stop)
        seen.append(_status(s, stop))

    _run(_engine(_watched(tmp_path, directory, {0: _enter("600")}, {1: ask}), _bars(3)))
    assert seen == ["PENDING_CANCEL"]


# ---- the ways a stop used to be taken down ------------------------------------------------


def _stop_after(tmp_path: Path, after: After, bars: int = 4) -> tuple[_Watched, str, dict]:
    """Run ``after`` against a quarantined position and say what became of its stop."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    kept: dict = {}

    def remember(s: _Watched, ctx) -> None:
        (kept["stop"],) = _slot_stops(s, ctx)
        kept["reached"] = _venue_cancels(s)
        after.get(2, lambda *_a: None)(s, ctx)

    strategy = _watched(tmp_path, directory, _ENTER_AND_FAIL, {**after, 2: remember})
    engine = _engine(strategy, _bars(bars))
    try:
        engine.run()
        status = strategy.cache.order(kept["stop"]).status.name
        kept["marked"] = _marked(directory, strategy)
    finally:
        engine.dispose()
    return strategy, status, kept


def test_stopping_the_strategy_leaves_a_quarantined_position_its_stop(tmp_path) -> None:
    _strategy, status, kept = _stop_after(tmp_path, {})
    assert (status, kept["reached"], kept["marked"]) == ("ACCEPTED", [], set())


_MS = 1_000_000


def _later(s: _Watched, after_ms: int, name: str, action: Callable[[], object]) -> None:
    s.clock.set_time_alert_ns(
        name, s.clock.timestamp_ns() + after_ms * _MS, callback=lambda _event: action()
    )


def test_a_preserving_shutdown_takes_the_entry_and_keeps_the_stop(tmp_path) -> None:
    """The runner cancels by id what could add risk, and waits until none of it is left. A
    stop it asked about by mistake stays."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def rest_and_fail(s: _Scripted, ctx, bar) -> None:
        seen["entry"] = _resting_entry(s)
        _fail_half_way(s, ctx, bar)

    def shut_down(s: _Watched, ctx) -> None:
        (seen["stop"],) = _slot_stops(s, ctx)
        s.prepare_shutdown("preserve")
        for order in s.cache.orders_open():
            s.cancel_order(order.client_order_id)
        _later(s, 200, "next-poll", lambda: look(s))

    def look(s: _Watched) -> None:
        seen["resting"] = [o.client_order_id for o in s.cache.orders_open()]

    strategy = _watched(tmp_path, directory, {0: _enter("600"), 1: rest_and_fail}, {2: shut_down})
    engine = _engine(strategy, _bars(4))
    try:
        engine.run()
        after_the_stop = _status(strategy, seen["stop"])
    finally:
        engine.dispose()
    assert seen["resting"] == [seen["stop"]] and after_the_stop == "ACCEPTED"


# ---- the runner's flatten before a stop ----------------------------------------------------


def _shut_down_flat(s: _Watched, seen: dict, *, first_ms: int = 0, every_ms: int = 200) -> None:
    """The runner's shutdown under a ``flatten`` policy, call for call: it declares the
    policy, then polls the cache. While anything rests it cancels each order by its id,
    once, and only with nothing left does it ask for the close."""
    s.prepare_shutdown("flatten")
    seen["before"] = {o.client_order_id for o in s.cache.orders()}
    seen["calls"] = []
    asked: set = set()

    def poll(left: int) -> None:
        orders, positions = s.cache.orders_open(), s.cache.positions_open()
        if not orders and not positions:
            seen["calls"].append("flat")
            return
        for order in orders:
            if order.client_order_id not in asked:
                asked.add(order.client_order_id)
                seen["calls"].append(order.client_order_id)
                s.cancel_order(order.client_order_id)
        if positions and not orders:
            seen["calls"].append("close")
            for instrument_id in {p.instrument_id for p in positions}:
                s.close_all_positions_with_fallback(instrument_id)
        if left:
            _later(s, every_ms, f"poll-{left}", lambda: poll(left - 1))

    if first_ms:
        _later(s, first_ms, "first-poll", lambda: poll(10))
    else:
        poll(10)


def _sent_since(s: _Watched, seen: dict) -> list:
    return [
        (o.order_type.name, o.side.name, o.status.name)
        for o in s.cache.orders()
        if o.client_order_id not in seen["before"]
    ]


_THE_CLOSE = [("MARKET", "SELL", "FILLED")]


@pytest.mark.parametrize("plain", [False, True], ids=["reduce-only", "plain"])
def test_a_flattening_shutdown_cancels_and_closes_a_quarantined_position(tmp_path, plain) -> None:
    """The close takes the engine's own way, or the strategy's ``submit_order`` once the
    venue has refused its reduce-only form."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def shut_down(s: _Watched, ctx) -> None:
        (seen["stop"],) = _slot_stops(s, ctx)
        if plain:
            ctx.order_tracker.record_reduce_only_refusal()
        _shut_down_flat(s, seen)

    def rest_and_fail(s: _Scripted, ctx, bar) -> None:
        seen["entry"] = _resting_entry(s)
        _fail_half_way(s, ctx, bar)

    strategy = _watched(tmp_path, directory, {0: _enter("600"), 1: rest_and_fail}, {2: shut_down})
    engine = _engine(strategy, _bars(5))
    try:
        engine.run()
        sent = _sent_since(strategy, seen)
        held = strategy.cache.positions_open()
        reasons = strategy.block_reasons
        state = _section(directory, strategy).state
    finally:
        engine.dispose()
    assert set(seen["calls"][:2]) == {seen["stop"], seen["entry"]}
    assert seen["calls"][2:] == ["close", "flat"]
    assert sent == _THE_CLOSE and held == []
    assert _QUARANTINED not in reasons and state == "flat"


def _asked_to_submit(s: _Watched) -> list:
    """Every order handed to the strategy's own ``submit_order`` from now on."""
    asked: list = []
    submit = s.submit_order

    def record(order):
        asked.append(order.client_order_id)
        return submit(order)

    s.submit_order = record
    return asked


def _quarantine_now(s: _Watched, ctx) -> None:
    with suppress(RuntimeError), s._checkpoint.event():
        _fail_half_way(s, ctx, None)


def test_a_flattening_shutdown_is_not_undone_by_what_the_slots_had_under_way(tmp_path) -> None:
    """An entry on its way when the shutdown is declared fills into a quarantined
    position whose stop has just been cancelled: no guard for it. The check of the
    coverage a fill before it had armed comes due before the close: no guard either."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def buy(s: _Watched) -> None:
        order = s.order_factory.market(
            instrument_id=_INSTRUMENT.id,
            order_side=OrderSide.BUY,
            quantity=_INSTRUMENT.make_qty(2),
        )
        s.submit_order(order)

    def add(s: _Watched, ctx) -> None:
        buy(s)
        _later(s, 900, "shutdown", lambda: shut_down(s, ctx))

    def shut_down(s: _Watched, ctx) -> None:
        buy(s)
        _quarantine_now(s, ctx)
        quarantine = s._protective_stops.quarantine
        look, start = quarantine.guard, s.clock.timestamp_ns()
        seen["looked at"] = []

        def guard(of, **how) -> None:
            seen["looked at"].append((s.clock.timestamp_ns() - start) // _MS)
            look(of, **how)

        quarantine.guard = guard
        seen["asked for"] = _asked_to_submit(s)
        _shut_down_flat(s, seen, every_ms=500)

    strategy = _watched(tmp_path, directory, {0: _enter("600")}, {2: add})
    engine = _engine(strategy, _bars(5))
    try:
        engine.run()
        sent = _sent_since(strategy, seen)
        held = strategy.cache.positions_open()
        bought = sum(
            (o.filled_qty.as_decimal() for o in strategy.cache.orders() if o.side == OrderSide.BUY),
            D("0"),
        )
    finally:
        engine.dispose()
    assert bought == D("10")
    assert seen["looked at"][0] == 0 and 100 in seen["looked at"], "the fill, the timer"
    assert seen["asked for"] == [], "a runner's order gate would have reserved for it"
    assert sent == _THE_CLOSE and held == []
    assert seen["calls"][1:] == ["close", "flat"]


def test_a_guard_held_back_by_whoever_stands_between_stays_back_in_a_flatten(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {"held": []}

    def cancelled_by_hand(s: _Watched, ctx) -> None:
        (stop,) = _slot_stops(s, ctx)
        s._venue_cancel_order(stop, None, None)
        s.submit_order = lambda order: seen["held"].append(order) or True

    def shut_down(s: _Watched, _ctx) -> None:
        del s.submit_order
        guard = seen["held"][-1]
        _shut_down_flat(s, seen, first_ms=100)
        seen["answer"] = s.submit_order(guard)

    strategy = _watched(tmp_path, directory, _ENTER_AND_FAIL, {2: cancelled_by_hand, 3: shut_down})
    engine = _engine(strategy, _bars(6))
    try:
        engine.run()
        sent = _sent_since(strategy, seen)
        held = strategy.cache.positions_open()
    finally:
        engine.dispose()
    assert seen["answer"] is False
    assert sent == _THE_CLOSE and held == []


def test_a_replacement_given_up_during_a_flatten_puts_no_stop_back(tmp_path) -> None:
    """The replacing stop never reached the venue and its time runs out between the
    cancel of the old one and the close."""
    seen: dict = {"held": []}

    def tighten(s: _Watched, ctx) -> None:
        s.submit_order = lambda order: seen["held"].append(order) or True
        decision = s.protect(ctx, D("95"))
        seen["decision"] = decision.action
        del s.submit_order
        _later(s, 29_900, "shutdown", lambda: shut_down(s))

    def shut_down(s: _Watched) -> None:
        _shut_down_flat(s, seen)
        seen["answer"] = s.submit_order(seen["held"][0])  # sent on only now
        seen["asked for"] = _asked_to_submit(s)

    strategy = _Watched(_config(tmp_path), {0: _enter("600")}, _PRICES, {1: tighten})
    strategy.declare_run_environment("backtest", use_reduce_only=True)
    engine = _engine(strategy, _bars(4))
    try:
        engine.run()
        (ctx,) = strategy._contexts.values()
        sent = _sent_since(strategy, seen)
        held = strategy.cache.positions_open()
        under_way = ctx.protective_slots.replacements()
    finally:
        engine.dispose()
    assert seen["decision"] is StopAction.REPLACE and len(seen["held"]) == 1
    assert under_way == {} and seen["answer"] is False and seen["asked for"] == []
    assert sent == _THE_CLOSE and held == []
    assert seen["calls"][1:] == ["close", "flat"]


@pytest.mark.parametrize("forgets_the_base", [False, True])
def test_a_flattening_shutdowns_leave_does_not_outlive_a_reset(tmp_path, forgets_the_base) -> None:
    """Run again, the strategy keeps a quarantined position's stop and guards it anew."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    class _Resets(_Watched):
        def on_reset(self) -> None:
            self._bar_index = self._seen_bars = -2
            if not forgets_the_base:
                super().on_reset()

    def ask(s: _Watched, ctx) -> None:
        (seen["stop"],) = _slot_stops(s, ctx)
        s.cancel_order(seen["stop"])
        s.cancel_all_orders(_INSTRUMENT.id)
        seen["status"] = _status(s, seen["stop"])
        s._venue_cancel_order(seen["stop"], None, None)  # by hand, at the venue

    def look(s: _Watched, ctx) -> None:
        seen["guards"] = [_status(s, o) for o in ctx.protective_slots.guard_ids()]

    strategy = _Resets(
        _config(tmp_path), _ENTER_AND_FAIL, _PRICES, {2: lambda s, _ctx: _shut_down_flat(s, {})}
    )
    strategy.declare_run_environment("testnet")
    strategy.declare_checkpoint_directory(directory)
    strategy.declare_reconciliation_confirmed("binance_perpetual")
    engine = _engine(strategy, _bars(6))
    try:
        engine.run()
        engine.reset()
        strategy.lift_block(BlockReason.MANUAL)  # the shutdown's pause, lifted by hand
        strategy._after = {2: ask, 4: look}
        engine.run()
    finally:
        engine.dispose()
    assert (seen["status"], seen["guards"]) == ("ACCEPTED", ["ACCEPTED"])


def test_a_strategy_that_stops_itself_over_bad_history_leaves_the_stop(tmp_path) -> None:
    from custos_toolkit.warmup.exceptions import CheckpointValidationError

    def bad_history(s: _Watched, _ctx) -> None:
        def replay(_data: object) -> None:
            raise CheckpointValidationError("the replayed state does not match")

        s._warmup_coordinator.handle_historical_data = replay
        s.on_historical_data(object())

    _strategy, status, kept = _stop_after(tmp_path, {2: bad_history})
    assert (status, kept["reached"], kept["marked"]) == ("ACCEPTED", [], set())


def test_the_cleanup_after_a_refused_close_leaves_the_stop(tmp_path) -> None:
    def close_refused(s: _Watched, ctx) -> None:
        # The stop is one the slots have lost, so nothing but the quarantine keeps it.
        ctx.protective_slots.clear()
        ctx.order_tracker.add_close_order("CLOSE-1")
        s._reconciler.handle_order_rejected(
            NS(instrument_id=_INSTRUMENT.id, client_order_id="CLOSE-1", reason="-2022")
        )

    _strategy, status, kept = _stop_after(tmp_path, {2: close_refused})
    assert (status, kept["reached"], kept["marked"]) == ("ACCEPTED", [], set())


@pytest.mark.parametrize("known_as", ["retired", "superseded"])
def test_a_stop_on_its_way_out_is_not_chased_further(tmp_path, known_as) -> None:
    def let_go(s: _Watched, ctx) -> None:
        (stop,) = _slot_stops(s, ctx)
        if known_as == "retired":
            ctx.protective_slots.retire_order(stop)
        else:
            ctx.protective_slots.superseded.add(stop)
        s._protective_stops.on_accepted(ctx, stop)

    _strategy, status, kept = _stop_after(tmp_path, {2: let_go}, bars=6)
    assert (status, kept["reached"], kept["marked"]) == ("ACCEPTED", [], set())


def test_clearing_the_slots_does_not_end_a_quarantine(tmp_path) -> None:
    seen: list = []

    def clear(s: _Watched, ctx) -> None:
        ctx.protective_slots.clear()
        s.resume()
        seen.append(_QUARANTINED in s.block_reasons)

    _stop_after(tmp_path, {2: clear})
    assert seen == [True]


# ---- what does go out ------------------------------------------------------------------------


def test_what_a_quarantined_position_gains_is_guarded_through_the_strategys_own_call(
    tmp_path,
) -> None:
    """A resting entry fills after the quarantine: the guard for it reaches the venue."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def enter_and_rest(s: _Scripted, ctx, bar):
        seen["resting"] = _resting_entry(s, price="99.5")
        return _enter("600")(s, ctx, bar)

    def look(s: _Watched, ctx) -> None:
        guards = ctx.protective_slots.guard_ids()
        seen["guards"] = [
            (o.quantity.as_decimal(), o.trigger_price.as_decimal(), o.status.name)
            for o in (s.cache.order(order_id) for order_id in guards)
        ]
        seen["on file"] = {g.order_id for g in _section(directory, s).guards}
        seen["known"] = {str(order_id) for order_id in guards}
        seen["entry"] = _status(s, seen["resting"])

    strategy = _watched(
        tmp_path, directory, {0: enter_and_rest, 1: _fail_half_way}, {1: look, 2: look, 3: look}
    )
    flat = ("100", "100", "100", "100")
    _run(_engine(strategy, [flat, flat, ("100", "100", "99", "100"), flat, flat]))
    assert seen["entry"] == "FILLED"
    ((quantity, trigger, status),) = seen["guards"]
    assert (trigger, status) == (D("90.0"), "ACCEPTED")
    assert quantity >= 1  # the simulated venue enlarges a reduce-only stop on its own
    assert seen["on file"] == seen["known"] != set()


def test_a_guard_sent_on_later_by_whoever_stands_between_still_goes_out(tmp_path) -> None:
    """A runner's order gate may take the order now and hand it on in its own time."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def cancelled_by_hand(s: _Watched, ctx) -> None:
        (stop,) = _slot_stops(s, ctx)
        s._venue_cancel_order(stop, None, None)
        seen["held"] = []

        def gate(order) -> bool:
            seen["held"].append(order)
            return True

        s.submit_order = gate

    def hand_on(s: _Watched, _ctx) -> None:
        del s.submit_order
        guard = seen["held"][-1]
        seen["answer"] = s.submit_order(guard)
        seen["guard"] = guard.client_order_id

    def look(s: _Watched, _ctx) -> None:
        seen["status"] = _status(s, seen["guard"])

    strategy = _watched(
        tmp_path, directory, _ENTER_AND_FAIL, {2: cancelled_by_hand, 3: hand_on, 4: look}
    )
    _run(_engine(strategy, _bars(6)))
    assert (seen["answer"], seen["status"]) == (None, "ACCEPTED")


def _closed_by_hand(s: _Watched, _ctx) -> None:
    (position,) = s.cache.positions_open()
    s.close_position(position)


@pytest.mark.parametrize("how", [_closed_by_hand, lambda s, _ctx: s.emergency_close()])
def test_a_quarantine_ends_when_the_venue_closed_the_position(tmp_path, how) -> None:
    """Closed by the runner or by hand, or in an emergency: the stops that are left go, and
    the strategy decides again."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def look(s: _Watched, ctx) -> None:
        (seen["stop"],) = _slot_stops(s, ctx)
        assert _QUARANTINED in s.block_reasons
        how(s, ctx)

    def later(s: _Watched, _ctx) -> None:
        seen["status"] = _status(s, seen["stop"])
        seen["reasons"] = s.block_reasons
        seen["state"] = _section(directory, s).state

    def decided(_s, _ctx, _bar) -> None:
        seen["decided"] = True

    strategy = _watched(tmp_path, directory, {**_ENTER_AND_FAIL, 2: decided}, {2: look, 3: later})
    _run(_engine(strategy, _bars(6)))
    assert (seen["status"], seen["reasons"], seen["state"]) == ("CANCELED", frozenset(), "flat")
    assert seen["decided"]


def test_an_emergency_close_opens_nothing_by_the_way(tmp_path) -> None:
    """Its leave is for the closing order it builds, for no order of the strategy's own: not
    one that adds to the position, nor one that would close it."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def close(s: _Watched, _ctx) -> None:
        every = s._venue_cancel_all_orders

        def cancel_every(*args) -> None:
            every(*args)
            if seen:
                return  # the cancels of the strategy's own stop, later
            order = s.order_factory.market(
                instrument_id=_INSTRUMENT.id,
                order_side=OrderSide.BUY,
                quantity=_INSTRUMENT.make_qty(1),
            )
            seen["entry"] = s.submit_order(order)
            exit_order = s.order_factory.market(
                instrument_id=_INSTRUMENT.id,
                order_side=OrderSide.SELL,
                quantity=_INSTRUMENT.make_qty(6),
            )
            seen["exit"] = s.submit_order(exit_order)

        s._venue_cancel_all_orders = cancel_every
        s._close_position_with_fallback = lambda _position: None
        s.emergency_close()

    strategy = _watched(tmp_path, directory, _ENTER_AND_FAIL, {2: close})
    _run(_engine(strategy, _bars(4)))
    assert seen == {"entry": False, "exit": False}


# ---- a start on a real strategy ----------------------------------------------------------------


def _first_run(tmp_path: Path, directory: Path, kind: type[_Watched] = _Watched) -> None:
    """A run that ends with its position open and says so in its file."""
    first = kind(_config(tmp_path), {0: _enter("600")}, _PRICES, {})
    first.declare_run_environment("testnet")
    first.declare_checkpoint_directory(directory)
    engine = _engine(first)
    try:
        engine.run()
    finally:
        engine.dispose()


@pytest.mark.parametrize("confirmed", [True, False])
def test_the_next_start_judges_a_flat_venue_by_whether_it_is_confirmed(tmp_path, confirmed) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    _first_run(tmp_path, directory)
    seen: list = []

    def look(s: _Watched, _ctx) -> None:
        seen.append((s.block_reasons, _section(directory, s).state))

    strategy = _watched(tmp_path, directory, {}, {0: look}, confirmed=confirmed)
    _run(_engine(strategy))
    if confirmed:
        assert seen == [(frozenset(), "flat")]
    else:
        assert seen == [(frozenset({_QUARANTINED}), "quarantined")]


def test_what_a_strategys_own_start_does_cannot_replace_what_the_file_says(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")

    class _Busy(_Watched):
        def on_strategy_start(self) -> None:
            super().on_strategy_start()
            self.protect(self._contexts[_INSTRUMENT.id], D("95"))

    _first_run(tmp_path, directory, _Busy)
    strategy = _Busy(_config(tmp_path), {}, _PRICES, {})
    strategy.declare_run_environment("testnet")
    strategy.declare_checkpoint_directory(directory)
    engine = _engine(strategy)
    try:
        engine.run()
        section = _section(directory, strategy)
    finally:
        engine.dispose()
    assert section.state == "quarantined"
    assert section.position is not None and section.position.quantity == D("6")


def test_an_operators_word_ends_the_quarantine_of_a_flat_instrument(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    _first_run(tmp_path, directory)
    seen: list = []

    def confirm(s: _Watched, _ctx) -> None:
        s.resume()
        seen.append(s.block_reasons)
        seen.append(s.confirm_instrument_flat(_INSTRUMENT.id))
        seen.append((s.block_reasons, _section(directory, s).state))

    def entered(s: _Watched, _ctx) -> None:
        seen.append(len(s.cache.positions_open()))

    # The first decision the strategy takes is the one of the bar that lifted it.
    script = {-1: _enter("600")}
    strategy = _watched(tmp_path, directory, script, {1: confirm, 2: entered}, confirmed=False)
    _run(_engine(strategy, _bars(5)))
    assert seen == [frozenset({_QUARANTINED}), True, (frozenset(), "flat"), 1]


def test_an_operators_word_is_for_a_started_strategy_that_prices_its_stops(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    strategy = _watched(tmp_path, directory, {}, {})
    with pytest.raises(RuntimeError, match="has started"):
        strategy.confirm_instrument_flat(_INSTRUMENT.id)
    strategy._mode = NS(uses_strategy_stops=False)
    with pytest.raises(RuntimeError, match="sl_tp_mode: strategy"):
        strategy.confirm_instrument_flat(_INSTRUMENT.id)


def test_a_quarantine_held_in_memory_ends_with_the_run(tmp_path) -> None:
    """Without a directory nothing is kept: the next start judges what is there then."""
    seen: list = []

    class _OwnReset(_Watched):
        def on_reset(self) -> None:
            self._bar_index = self._seen_bars = -2  # its own state only

    def look(s: _Watched, ctx) -> None:
        s._checkpoint.quarantine(ctx, "a test")
        seen.append(s.block_reasons)

    strategy = _OwnReset(_config(tmp_path), {}, _PRICES, {1: look})
    strategy.declare_run_environment("testnet")
    engine = _engine(strategy)
    try:
        engine.run()
        engine.reset()
        strategy._after = {0: lambda s, _ctx: seen.append(s.block_reasons)}
        engine.run()
    finally:
        engine.dispose()
    assert seen == [frozenset({_QUARANTINED}), frozenset()]


def _start_over(s: _Scripted, ctx) -> None:
    """Forget what the process knows and run the start's recovery on what the venue and
    the file say, as a fresh process would."""
    directory = s.checkpoint_directory
    assert directory is not None
    s._checkpoint.open(directory)
    ctx.protective_slots = ProtectiveSlots()
    ctx.order_tracker = OrderTracker()
    ctx.position_tracker.clear_pending_signal()
    s._protective_stops = ProtectiveStopCoordinator(s)
    with s._checkpoint.event():
        s._checkpoint.restore_numbering()
        s._reconciler.recover_from_existing_positions()
        s._checkpoint.after_recovery()


def test_on_the_engine_a_restart_takes_everything_back_and_goes_on(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def over(s: _Watched, ctx) -> None:
        seen["before"] = _section(directory, s)
        seen["stop"] = _slot_stops(s, ctx)
        _start_over(s, ctx)
        seen["after"] = _section(directory, s)
        seen["reasons"] = s.block_reasons

    def look(s: _Watched, ctx) -> None:
        seen["later"] = _slot_stops(s, ctx)

    strategy = _watched(
        tmp_path, directory, {0: _enter("600"), 2: _protect("85")}, {1: over, 3: look}
    )
    _run(_engine(strategy, _bars(5)))
    before, after = seen["before"], seen["after"]
    assert (after.position, after.slots, after.orders) == (
        before.position,
        before.slots,
        before.orders,
    )
    assert seen["reasons"] == frozenset() and seen["later"] == seen["stop"]
    (decision,) = strategy.decisions
    assert decision.action is StopAction.REFUSED, "looser than the stop taken back"


def test_on_the_engine_a_position_changed_meanwhile_fails_closed(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def grow(s: _Watched, ctx) -> None:
        # What the process never heard of: the file still says six.
        s._checkpoint.writer = lambda *_a: None
        order = s.order_factory.market(
            instrument_id=_INSTRUMENT.id,
            order_side=OrderSide.BUY,
            quantity=_INSTRUMENT.make_qty(2),
        )
        s.submit_order(order)

    def over(s: _Watched, ctx) -> None:
        from custos_toolkit_nautilus.adapter.protective_checkpoint import write_checkpoint_file

        reached = _venue_cancels(s)
        s._checkpoint.writer = write_checkpoint_file
        _start_over(s, ctx)
        seen["reasons"] = s.block_reasons
        seen["reached"] = list(reached)
        seen["reason"] = _section(directory, s).quarantine_reason

    strategy = _watched(tmp_path, directory, {0: _enter("600")}, {1: grow, 2: over})
    _run(_engine(strategy, _bars(4)))
    assert seen["reasons"] == frozenset({_QUARANTINED})
    assert seen["reached"] == []
    assert seen["reason"]


def test_on_the_engine_an_entry_left_resting_over_a_restart_is_the_slots_own(tmp_path) -> None:
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def enter_and_rest(s: _Scripted, ctx, bar):
        seen["resting"] = _resting_entry(s, price="99.5")
        return _enter("600")(s, ctx, bar)

    def look(s: _Watched, ctx) -> None:
        slot = ctx.protective_slots.position
        seen["slot"] = (slot.entry_quantity, slot.entry_average)
        seen["reasons"] = s.block_reasons
        seen["entry"] = _status(s, seen["resting"])

    strategy = _watched(
        tmp_path, directory, {0: enter_and_rest}, {1: lambda s, ctx: _start_over(s, ctx), 2: look}
    )
    flat = ("100", "100", "100", "100")
    _run(_engine(strategy, [flat, flat, ("100", "100", "99", "100"), flat]))
    assert seen["entry"] == "FILLED"
    assert seen["slot"] == (D("7"), (D("600") + D("99.5")) / 7)
    assert seen["reasons"] == frozenset()


def test_on_the_engine_a_fill_through_zero_leaves_the_new_side_its_stop(tmp_path) -> None:
    """The engine reports the fill, then the long closed, then the short opened."""
    directory = _private(tmp_path.resolve() / "checkpoint")
    seen: dict = {}

    def turn(s: _Watched, ctx) -> None:
        (seen["long's"],) = _slot_stops(s, ctx)
        s._prices = {"position": D("110")}
        order = s.order_factory.market(
            instrument_id=_INSTRUMENT.id,
            order_side=OrderSide.SELL,
            quantity=_INSTRUMENT.make_qty(8),
        )
        s.submit_order(order)

    def look(s: _Watched, ctx) -> None:
        (position,) = s.cache.positions_open()
        (stop,) = [s.cache.order(o) for o in _slot_stops(s, ctx)]
        seen["position"] = D(str(position.signed_qty))
        seen["stop"] = (stop.side, stop.quantity.as_decimal(), stop.trigger_price.as_decimal())
        seen["long's"] = _status(s, seen["long's"])
        seen["reasons"] = s.block_reasons

    strategy = _watched(tmp_path, directory, {0: _enter("600")}, {1: turn, 2: look})
    _run(_engine(strategy, _bars(4)))
    assert seen["position"] == D("-2")
    assert seen["stop"] == (OrderSide.BUY, D("2"), D("110"))
    assert seen["long's"] == "CANCELED"
    assert seen["reasons"] == frozenset()
