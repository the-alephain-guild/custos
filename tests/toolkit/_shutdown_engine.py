"""Shared set-up for the shutdown-protection tests: a scripted strategy in any SL/TP mode,
run through a real BacktestEngine on the simulated Binance perpetual venue.

``mode_config`` writes the configuration a test needs; ``Recorded`` keeps what the
strategy logs, so a test can count the lines it is about.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

from custos_toolkit.config import load_config
from custos_toolkit_nautilus.adapter.trading_config import (
    NautilusTradingStrategyConfig,
    build_nautilus_base_config,
)
from nautilus_trader.model import OrderType

from tests.toolkit.test_protective_quarantine_on_engine import _Watched

_SECOND_NS = 1_000_000_000


def mode_config(
    directory: Path,
    mode: str,
    *,
    connector: str = "binance_perpetual",
    stop_method: str = "fixed",
    trailing_pct: str | None = None,
    take_profit: str = "fixed",
    position_mode: str | None = None,
    pairs: str = "BTC-USDT",
) -> NautilusTradingStrategyConfig:
    """A long-only market-order strategy in ``mode`` on ``connector``."""
    trailing = (
        f"      trailing:\n        trailing_pct:\n          value: {trailing_pct}\n"
        if trailing_pct is not None
        else ""
    )
    position = f"  position_mode:\n    value: {position_mode}\n" if position_mode else ""
    (directory / "config.yaml").write_text(
        "strategy:\n"
        "  name: shutdown\n"
        "trading:\n"
        "  connector:\n"
        f"    value: {connector}\n"
        "  pairs:\n"
        f"    value: [{pairs}]\n"
        "  direction:\n"
        "    value: long\n"
        "  order_type:\n"
        "    value: market\n"
        f"{position}"
        "risk:\n"
        "  trade:\n"
        "    sl_tp_mode:\n"
        f"      value: {mode}\n"
        "    max_loss_pct:\n"
        "      value: 0.2\n"
        "    stop_loss:\n"
        "      method:\n"
        f"        value: {stop_method}\n"
        f"{trailing}"
        "    take_profit:\n"
        "      method:\n"
        f"        value: {take_profit}\n",
        encoding="utf-8",
    )
    return NautilusTradingStrategyConfig(
        **build_nautilus_base_config(load_config(directory / "config.yaml"))
    )


class Recorded(_Watched):
    """The watched strategy, with what it logs kept for the test."""

    @property
    def log(self):  # type: ignore[override]
        recorded = self.__dict__.get("_recorded_log")
        if recorded is None:
            recorded = self.__dict__["_recorded_log"] = MagicMock()
        return recorded

    def lines(self, level: str, event: str) -> list[str]:
        """The messages logged at ``level`` that carry ``event``."""
        calls = getattr(self.log, level).call_args_list
        return [str(call.args[0]) for call in calls if event in str(call.args[0])]


def stops(s: _Watched, ctx) -> list:
    """Every stop of the instrument the cache knows, in the order it was built."""
    return [
        o
        for o in s.cache.orders(instrument_id=ctx.instrument_id)
        if o.order_type in (OrderType.STOP_MARKET, OrderType.TRAILING_STOP_MARKET)
    ]


def resting_stops(s: _Watched, ctx) -> list:
    return [o for o in stops(s, ctx) if o.is_open]


def repair_timers(s: _Watched) -> list[str]:
    return [name for name in s.clock.timer_names() if name.startswith("shutdown-repair-")]


def seconds_after(start_ns: int, at_ns: int) -> Decimal:
    return Decimal(at_ns - start_ns) / Decimal(_SECOND_NS)
