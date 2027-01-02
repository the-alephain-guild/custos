"""A new entry signal while the last entry has no answer yet, on a real BacktestEngine.

The strategy here enters only while it holds nothing, so an entry it has sent and not heard
back about looks to it like no entry at all.
"""

from __future__ import annotations

import pytest

pytest.importorskip("nautilus_trader")

from tests.toolkit._protective_harness import any_venue_measured  # noqa: E402,F401

pytestmark = pytest.mark.usefixtures("any_venue_measured")

from decimal import Decimal  # noqa: E402

from custos_toolkit_nautilus.adapter.protective_slots import POSITION_SLOT  # noqa: E402
from nautilus_trader.execution import StaticLatencyModel  # noqa: E402
from nautilus_trader.model import QuoteTick  # noqa: E402

from tests.toolkit.test_protective_checkpoint_on_engine import _engine, _strategy  # noqa: E402
from tests.toolkit.test_protective_quarantine_on_engine import _bars  # noqa: E402
from tests.toolkit.test_protective_slots_on_engine import (  # noqa: E402
    _HOUR_NS,
    _INSTRUMENT,
    NautilusTradingStrategyConfig,
    _config,
    _enter,
    _exit,
    _Scripted,
    build_nautilus_base_config,
    load_config,
)


@pytest.mark.parametrize(
    ("answered_after_bars", "status_at_the_second_signal"),
    [(0, "FILLED"), (0.5, "FILLED"), (1.5, "SUBMITTED"), (3.5, "SUBMITTED")],
)
def test_an_entry_without_an_answer_is_not_sent_a_second_time(
    tmp_path, answered_after_bars, status_at_the_second_signal
) -> None:
    seen: list[str] = []

    def enter_while_flat(s, ctx, bar):
        seen.append(",".join(o.status.name for o in s.cache.orders() if not o.is_reduce_only))
        if s.cache.positions_open(instrument_id=ctx.instrument_id):
            return None
        return _enter("600")(s, ctx, bar)

    strategy = _strategy(tmp_path, dict.fromkeys(range(6), enter_while_flat))
    latency = StaticLatencyModel(base_latency_nanos=int(answered_after_bars * _HOUR_NS))
    engine = _engine(strategy, _bars(8), latency=latency)
    try:
        engine.run()
        held = [p.quantity.as_decimal() for p in strategy.cache.positions_open()]
        entries = [o for o in strategy.cache.orders() if not o.is_reduce_only]
    finally:
        engine.dispose()
    assert seen[:2] == ["", status_at_the_second_signal]
    assert (len(entries), held) == (1, [Decimal("6")])


# ---- the late answer is a fill -------------------------------------------------------

_MODES = ("exchange", "hybrid", "native_trailing", "tick", "strategy")
# Which modes rest a stop at the venue, and which watch the price here.
_RESTS_A_STOP = {"exchange", "hybrid", "native_trailing", "strategy"}
_STOPS = {"STOP_MARKET", "TRAILING_STOP_MARKET"}
_WATCHES_TICKS = {"hybrid", "tick"}


class _AtTheFill(_Scripted):
    """Writes down, inside every entry fill, what already protects the position."""

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.at_fill: list[tuple[Decimal, Decimal, bool]] = []

    def on_order_filled(self, event) -> None:
        super().on_order_filled(event)
        order = self.cache.order(event.client_order_id)
        if order.is_reduce_only:
            return
        held = sum((p.quantity.as_decimal() for p in self.cache.positions_open()), Decimal(0))
        covered = sum(
            (
                o.quantity.as_decimal()
                for o in self.cache.orders()
                if o.is_reduce_only and not o.is_closed and o.order_type.name in _STOPS
            ),
            Decimal(0),
        )
        (ctx,) = self._contexts.values()
        watching = ctx.tick_monitor is not None and ctx.tick_monitor.is_active
        self.at_fill.append((held, covered, watching))


def _in_mode(tmp_path, mode: str, script) -> _AtTheFill:
    _config(tmp_path, max_loss_pct="0.05")
    path = tmp_path / "config.yaml"
    text = path.read_text(encoding="utf-8").replace("value: strategy", f"value: {mode}")
    path.write_text(text, encoding="utf-8")
    config = NautilusTradingStrategyConfig(**build_nautilus_base_config(load_config(path)))
    return _AtTheFill(config, script, {POSITION_SLOT: Decimal("80")})


def _enter_at_the_price(s, ctx, bar):
    """An entry on every bar while flat, resting at 100 for what is not filled at once."""
    if s.cache.positions_open(instrument_id=ctx.instrument_id):
        return None
    signal = _enter("600")(s, ctx, bar)
    signal.order_type = "limit"
    signal.order_price_offset = Decimal("0")
    return signal


def _quotes(*sizes: tuple[float, str]) -> list[QuoteTick]:
    """The book at 100, offering no more than each size from each hour on."""
    price = _INSTRUMENT.make_price(Decimal("100"))
    ticks = []
    for hour, size in sizes:
        quantity, at = _INSTRUMENT.make_qty(Decimal(size)), int(hour * _HOUR_NS)
        ticks.append(QuoteTick(_INSTRUMENT.id, price, price, quantity, quantity, at, at))
    return ticks


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize(
    ("offered", "fills"),
    [
        # The first word on the order is that all of it filled.
        (_quotes((3.55, "1000")), ["6"]),
        # The first word is that part of it filled; the rest comes later.
        (_quotes((3.55, "2"), (3.7, "2"), (3.8, "2")), ["2", "4", "6"]),
    ],
    ids=["filled", "filled in part first"],
)
def test_a_late_fill_is_protected_in_the_fill_itself(tmp_path, mode, offered, fills) -> None:
    strategy = _in_mode(tmp_path, mode, dict.fromkeys(range(6), _enter_at_the_price))
    # Sent on bar 2, answered at 3.5: the signal of bar 3 finds it unanswered.
    latency = StaticLatencyModel(base_latency_nanos=int(1.5 * _HOUR_NS))
    engine = _engine(strategy, _bars(4), latency=latency)
    engine.add_data(offered)
    try:
        engine.run()
        entries = [o for o in strategy.cache.orders() if not o.is_reduce_only]
    finally:
        engine.dispose()
    assert len(entries) == 1
    assert [held for held, _covered, _watching in strategy.at_fill] == [Decimal(q) for q in fills]
    for lot, (held, covered, watching) in enumerate(strategy.at_fill):
        if mode == "strategy" and lot > 0:
            # Its one stop is resized a second after the last lot, not once per lot.
            assert covered > 0
        else:
            assert covered == (held if mode in _RESTS_A_STOP else 0)
        assert watching is (mode in _WATCHES_TICKS)


# ---- what must not wait --------------------------------------------------------------


def _entry_status(strategy, index: int) -> str:
    entries = [o for o in strategy.cache.orders() if not o.is_reduce_only]
    return sorted(entries, key=lambda order: order.ts_init)[index].status.name


def test_an_exit_goes_out_while_an_add_has_no_answer(tmp_path) -> None:
    status: list[str] = []

    def exit_now(s, ctx, bar):
        status.append(_entry_status(s, 1))
        return _exit()(s, ctx, bar)

    script = {0: _enter("600"), 2: _enter("200"), 3: exit_now}
    strategy = _in_mode(tmp_path, "exchange", script)
    latency = StaticLatencyModel(base_latency_nanos=int(1.5 * _HOUR_NS))
    engine = _engine(strategy, _bars(5), latency=latency)
    try:
        engine.run()
        sent = [
            (o.ts_init / _HOUR_NS, o.quantity.as_decimal())
            for o in strategy.cache.orders()
            if o.is_reduce_only and o.order_type.name == "MARKET"
        ]
    finally:
        engine.dispose()
    assert status == ["SUBMITTED"]
    assert sorted(sent)[0] == (5.0, Decimal("6")), "the exit waited for the add's answer"


@pytest.mark.parametrize("mode", ["exchange", "hybrid", "strategy"])
def test_a_stop_fires_while_an_add_has_no_answer_and_the_add_is_protected(tmp_path, mode) -> None:
    """The stop closes the position the add was meant for; the add still fills afterwards."""
    script = {0: _enter("600"), 3: _enter("200")}
    strategy = _in_mode(tmp_path, mode, script)
    latency = StaticLatencyModel(base_latency_nanos=int(1.4 * _HOUR_NS))
    # Bar 2 sends the entry, filled at 3.45; its stop rests from 4.9. Bar 5 sends the add,
    # filled at 6.5; the price falls through the stop at 5.5.
    engine = _engine(strategy, _bars(5), latency=latency)
    size = _INSTRUMENT.make_qty(1_000)
    for hour, at_price in ((3.45, "100"), (4.9, "100"), (5.5, "88"), (6.5, "88"), (6.6, "88")):
        at, price = int(hour * _HOUR_NS), _INSTRUMENT.make_price(Decimal(at_price))
        engine.add_data([QuoteTick(_INSTRUMENT.id, price, price, size, size, at, at)])
    try:
        engine.run()
        stops = [
            o.ts_last / _HOUR_NS
            for o in strategy.cache.orders()
            if o.is_reduce_only and o.order_type.name in _STOPS and o.status.name == "FILLED"
        ]
    finally:
        engine.dispose()
    assert 5.5 in stops
    assert strategy.at_fill[-1][:2] == (Decimal("2"), Decimal("2"))


@pytest.mark.parametrize("trigger", ["exit", "stop"])
@pytest.mark.parametrize("loss_at", ["before_signal", "during_sizing"])
def test_lost_balance_holds_explicit_add_and_keeps_the_existing_exit(
    tmp_path, monkeypatch, trigger, loss_at
) -> None:
    """An explicit amount must not override a lost quote balance."""
    observed = []

    def add(s, ctx, bar):
        def lose_balance():
            monkeypatch.setattr(s._equity_provider, "_free_balance", lambda: None)

        if loss_at == "during_sizing":
            size = s._sizing_coordinator.default_position_size

            def size_after_loss(*args):
                lose_balance()
                return size(*args)

            monkeypatch.setattr(s._sizing_coordinator, "default_position_size", size_after_loss)
        else:
            lose_balance()
        return _enter("200")(s, ctx, bar)

    def check(s, ctx, bar):
        observed.append(
            (
                s._equity_provider.entry_balance(),
                [p.quantity.as_decimal() for p in s.cache.positions_open()],
                [
                    o.quantity.as_decimal()
                    for o in s.cache.orders_open()
                    if o.is_reduce_only and o.order_type.name in _STOPS
                ],
            )
        )
        return _exit()(s, ctx, bar) if trigger == "exit" else None

    strategy = _in_mode(tmp_path, "exchange", {0: _enter("600"), 2: add, 3: check})
    bars = _bars(7)
    if trigger == "stop":
        bars = [*bars[:4], ("100", "100", "85", "85"), *[("85",) * 4] * 2]
    engine = _engine(strategy, bars)
    try:
        engine.run()
        assert observed == [(Decimal(0), [Decimal("6")], [Decimal("6")])]
        assert len([o for o in strategy.cache.orders() if not o.is_reduce_only]) == 1
        assert not strategy.cache.positions_open()
        closing = [
            o for o in strategy.cache.orders() if o.is_reduce_only and o.status.name == "FILLED"
        ]
        assert len(closing) == 1
        assert closing[0].order_type.name == ("MARKET" if trigger == "exit" else "STOP_MARKET")
    finally:
        engine.dispose()
