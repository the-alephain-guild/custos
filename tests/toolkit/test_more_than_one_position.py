"""The toolkit follows one position for each instrument. With a second one nothing new goes out."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit.signals.types import Signal, SignalDirection
from custos_toolkit_nautilus.adapter.coordinators import SignalExecutionCoordinator
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode
from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy
from nautilus_trader.model import OrderSide, OrderType

from tests.toolkit._strategy_harness import Harness

D = Decimal
_MINUTE_NS = 60 * 1_000_000_000


def _two(strategy: str | None = None) -> Harness:
    """A long of one, and a short beside it as an account in hedge mode has."""
    h = Harness(mode=SLTPMode.EXCHANGE)
    held = h.positions[0]
    second = NS(**vars(held))
    held.strategy_id = h.strategy_id
    second.strategy_id = strategy or h.strategy_id
    second.is_long, second.is_short, second.side = False, True, "SHORT"
    h.positions.append(second)
    return h


def _errors(h: Harness) -> list[str]:
    return [call.args[0] for call in h.log.error.call_args_list]


@pytest.mark.parametrize(
    ("strategy", "direction", "held"),
    [
        (None, SignalDirection.ENTER_LONG, True),
        (None, SignalDirection.ENTER_SHORT, True),
        ("Another-000", SignalDirection.ENTER_LONG, False),
    ],
)
def test_no_entry_goes_out(strategy, direction, held) -> None:
    """Nor is one of them closed for an entry on the other side. A position of another
    strategy, as in a backtest of both, is no second one."""
    h = _two(strategy)
    signal = Signal(direction=direction, price=D("100"))
    SignalExecutionCoordinator(h).execute_entry_for_pair(
        h.ctx, signal, D("100"), NS(close=D("100"))
    )
    assert (h.sent == []) is held
    assert any("several_positions" in line for line in _errors(h)) is held


def test_an_exit_still_goes_out() -> None:
    h = _two()
    h.ctx.execution_manager = NS(
        create_exit_order=lambda **_kw: h.order(
            OrderType.MARKET, order_side=OrderSide.SELL, quantity=D("1")
        )
    )
    leave = Signal(direction=SignalDirection.EXIT_LONG, price=D("100"))
    SignalExecutionCoordinator(h).execute_exit_for_pair(h.ctx, leave, NS(close=D("100")))
    assert len(h.sent) == 1


def test_it_is_said_at_once_and_every_hour_until_one_is_left() -> None:
    h = _two()
    several = SignalExecutionCoordinator(h).holds_several_positions
    start, said = h.now_ns, []
    for minute in range(121):
        h.now_ns = start + minute * _MINUTE_NS
        before = len(_errors(h))
        assert several(h.ctx)
        if len(_errors(h)) > before:
            said.append(minute)
    assert said == [0, 60, 120]
    second = h.positions.pop()
    assert not several(h.ctx)
    h.positions.append(second)
    h.now_ns += _MINUTE_NS
    assert several(h.ctx) and len(_errors(h)) == 4


def test_every_bar_looks() -> None:
    s = MagicMock()
    s._spot_shorts.at.return_value = object()
    NautilusTradingStrategy._on_bar_risk_hygiene(s, MagicMock())
    assert s._signal_execution_coordinator.holds_several_positions.called
