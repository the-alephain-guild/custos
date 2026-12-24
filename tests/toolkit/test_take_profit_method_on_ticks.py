"""What each take-profit method does in the modes that take profits on ticks."""

from __future__ import annotations

from decimal import Decimal

import pytest
from custos_toolkit_nautilus.adapter.config.risk import TakeProfitConfig, TradeRiskConfig
from custos_toolkit_nautilus.adapter.tick_monitor import TickMonitorManager


@pytest.mark.parametrize("mode", ["hybrid", "tick"])
def test_none_takes_no_profit(mode) -> None:
    monitor = TickMonitorManager.from_config(
        TradeRiskConfig(sl_tp_mode=mode, take_profit=TakeProfitConfig(method="none")), mode
    )
    monitor.init_position(Decimal("100"), True, entry_atr=Decimal("2"))
    assert all(monitor.check(price) is None for price in range(100, 200))


def test_a_method_that_does_not_exist_is_refused() -> None:
    with pytest.raises(ValueError, match="take_profit.method"):
        TakeProfitConfig(method="atrr")
