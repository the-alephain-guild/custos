"""What each take-profit method does in the modes that take profits on ticks."""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("nautilus_trader")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from custos_toolkit.config.loader import load_config  # noqa: E402
from custos_toolkit_nautilus.adapter.config.risk import (  # noqa: E402
    TakeProfitAtrConfig,
    TakeProfitConfig,
    TradeRiskConfig,
)
from custos_toolkit_nautilus.adapter.coordinators.config_summary_logger import (  # noqa: E402
    ConfigSummaryLogger,
)
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode  # noqa: E402
from custos_toolkit_nautilus.adapter.tick_monitor import TickMonitorManager  # noqa: E402
from nautilus_trader.model import AggressorSide, OrderType, TradeId, TradeTick  # noqa: E402

from tests.toolkit._protective_harness import any_venue_measured  # noqa: E402,F401
from tests.toolkit._strategy_harness import Harness  # noqa: E402
from tests.toolkit.test_a_stop_the_market_passed import _risk  # noqa: E402
from tests.toolkit.test_config_summary_logger import _messages, _strategy  # noqa: E402
from tests.toolkit.test_protective_slots_on_engine import _INSTRUMENT  # noqa: E402
from tests.toolkit.test_reversal_closes_first import (  # noqa: E402
    _HOUR_NS,
    _engine,
    _enter,
    _enter_short,
    _in_mode,
)

pytestmark = pytest.mark.usefixtures("any_venue_measured")

D = Decimal
_MODES = ["hybrid", "tick"]


def _monitor(take_profit: TakeProfitConfig, mode: str = "hybrid") -> TickMonitorManager:
    return TickMonitorManager.from_config(
        TradeRiskConfig(sl_tp_mode=mode, take_profit=take_profit), mode
    )


def _first_exit(monitor: TickMonitorManager, *, is_long: bool = True) -> Decimal | None:
    for step in range(1, 3_001):
        price = D("100") + D(step) / 100 * (1 if is_long else -1)
        if monitor.check(price) is not None:
            return price
    return None


@pytest.mark.parametrize("mode", _MODES)
def test_none_takes_no_profit(mode) -> None:
    monitor = _monitor(TakeProfitConfig(method="none", method_written=True), mode)
    monitor.init_position(D("100"), True, entry_atr=D("2"))
    assert _first_exit(monitor) is None


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize(("is_long", "at"), [(True, "106"), (False, "94")])
def test_an_atr_take_profit_is_where_exchange_mode_rests_it(mode, is_long, at) -> None:
    config = TakeProfitConfig(atr=TakeProfitAtrConfig(multiplier=3.0), method_written=True)
    monitor = _monitor(config, mode)
    monitor.init_position(D("100"), is_long, entry_atr=D("2"))
    assert _first_exit(monitor, is_long=is_long) == D(at)


def test_a_method_nobody_set_stays_at_four_percent() -> None:
    monitor = _monitor(TakeProfitConfig())
    monitor.init_position(D("100"), True, entry_atr=D("0.5"))
    assert _first_exit(monitor) == D("104")


def test_a_method_that_does_not_exist_is_refused() -> None:
    with pytest.raises(ValueError, match="take_profit.method"):
        TakeProfitConfig(method="atrr")


@pytest.mark.parametrize("atr", [None, D("0")])
def test_without_an_atr_nothing_is_taken(atr) -> None:
    monitor = _monitor(TakeProfitConfig(method_written=True))
    monitor.init_position(D("100"), True, entry_atr=atr)
    assert _first_exit(monitor) is None


def test_the_first_atr_there_is_becomes_the_positions() -> None:
    """A position a start found, or one opened while the indicator warmed up."""
    config = TakeProfitConfig(atr=TakeProfitAtrConfig(multiplier=3.0), method_written=True)
    h = Harness(mode=SLTPMode.HYBRID, monitor=_monitor(config))
    h.cache.account_for_venue = lambda _venue: NS(account_type="MARGIN")
    h.ctx.tick_monitor.init_position(D("100"), True)
    h.ctx.indicators["atr"].initialized = False
    h.tick("120")
    assert h.closed == []
    h.ctx.indicators["atr"].initialized = True
    h.tick("105.9")
    assert h.closed == []
    h.ctx.indicators["atr"].value = D("9")
    h.tick("106")
    assert len(h.closed) == 1, "the first one stays"


def test_another_method_asks_for_no_atr() -> None:
    monitor = _monitor(TakeProfitConfig(method="none", method_written=True))
    monitor.init_position(D("100"), True)
    assert not monitor.lacks_atr


@pytest.mark.parametrize(
    ("text", "method", "written"),
    [
        ("", "atr", False),
        ("      method:\n        value: atr\n", "atr", True),
        ("      method:\n        value: none\n", "none", True),
        ("      atr:\n        multiplier:\n          value: 6.0\n", "atr", True),
        ("      fixed:\n        value:\n          value: 0.03\n", "atr", False),
    ],
)
def test_what_somebody_wrote_is_told_from_the_default(tmp_path, text, method, written) -> None:
    path = tmp_path / "config.yaml"
    head = "strategy:\n  name: s\n"
    path.write_text(
        head + (f"risk:\n  trade:\n    take_profit:\n{text}" if text else ""), encoding="utf-8"
    )
    found = _risk(load_config(path)).take_profit
    assert (found.method, found.method_written) == (method, written)


@pytest.mark.parametrize(
    ("mode", "written", "said"),
    [
        ("hybrid", False, "take_profit=fixed(4.0%, risk.trade.take_profit.method is not set)"),
        ("hybrid", True, "take_profit=atr(3.0x)"),
        ("exchange", False, "take_profit=atr(3.0x)"),
    ],
)
def test_the_start_says_what_will_be_done(mode, written, said) -> None:
    s = _strategy(sl_tp_mode=mode)
    s.config.risk.trade.take_profit.method = "atr"
    s.config.risk.trade.take_profit.method_written = written
    ConfigSummaryLogger(s).log_config_summary()
    assert said in _messages(s.log)


_THREE_ATRS = (
    "    take_profit:\n      method:\n        value: atr\n"
    "      atr:\n        multiplier:\n          value: 3.0\n"
)


@pytest.mark.parametrize(
    ("take_profit", "side", "left_at"),
    [
        ("    take_profit:\n      method:\n        value: none\n", 1, None),
        (_THREE_ATRS, 1, 106.5),
        (_THREE_ATRS, -1, 93.5),
        ("", 1, 104.5),
    ],
    ids=["none", "atr, long", "atr, short", "not set"],
)
def test_on_the_engine(tmp_path, take_profit, side, left_at) -> None:
    """Every bar spans two, so the ATR is 2. After the third the price moves away in steps
    of a half, one trade a second: the first at the target takes the stop down, the next one
    closes."""
    enter = _enter("600") if side > 0 else _enter_short("600")
    # An ATR of one bar, so that three are enough.
    shape = f"    atr_period:\n      value: 1\n{take_profit}"
    strategy = _in_mode(tmp_path, "hybrid", {0: enter}, take_profit=shape)
    engine = _engine(strategy, [("100", "101", "99", "100")] * 3)
    size = _INSTRUMENT.make_qty(1_000)
    trades = []
    for step in range(1, 30):
        at = 3 * _HOUR_NS + step * 1_000_000_000
        price = _INSTRUMENT.make_price(D("100") + side * D(step) / 2)
        trades.append(
            TradeTick(_INSTRUMENT.id, price, size, AggressorSide.BUY, TradeId(str(step)), at, at)
        )
    engine.add_data(trades)
    try:
        engine.run()
        exits = [
            float(o.avg_px)
            for o in strategy.cache.orders()
            if o.order_type is OrderType.MARKET and o.is_reduce_only
        ]
    finally:
        engine.dispose()
    assert exits == ([] if left_at is None else [left_at])
