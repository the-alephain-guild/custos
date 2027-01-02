"""An account at Binance that stands at the leverage it was asked for.

Import the fixture into a module that starts strategies on a Binance perpetual without an
exchange. The check itself is tested in ``tests/engines/nautilus/test_binance_leverage_check``.
"""

from __future__ import annotations

import pytest

from custos.engines.nautilus import host as nautilus_host
from custos.engines.nautilus.binance_account_reader import Reading


@pytest.fixture(autouse=True)
def account_at_the_signed_leverage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        nautilus_host,
        "leverage_reader",
        lambda spec, _credential, _proxy: lambda _symbol: Reading(spec["leverage"], None, 0, None),
    )
