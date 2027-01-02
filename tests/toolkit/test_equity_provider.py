# tests/test_equity_provider.py
"""EquityProvider against a mock strategy.

The component reads the capital figures and was lifted off the strategy class. A
SimpleNamespace and MagicMock stand in for the injected strategy. These cover the
sizing figure (get_effective_capital: fixed_capital takes initial_capital, compound
takes the real balance), the risk figure (get_risk_equity: equity when healthy, a free
balance fallback with a warning when understated or raising) and the last-resort value.
"""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("custos_toolkit_nautilus")

from custos_toolkit_nautilus.adapter.coordinators import EquityProvider  # noqa: E402

QUOTE = object()  # An opaque quote-currency sentinel, used as the balances/equity key


def _strategy(
    *,
    capital_mode="compound",
    initial_capital=5000,
    pairs=("BTC-USDT",),
    instrument=...,
    balances=None,
    equity_dict=None,
    missing=(),
):
    if instrument is ...:
        instrument = SimpleNamespace(quote_currency=QUOTE)
    instrument_id = SimpleNamespace(venue="BINANCE")
    account = MagicMock()
    account.balances.return_value = balances
    cache = MagicMock()
    cache.instrument.return_value = instrument
    portfolio = MagicMock()
    portfolio.account.return_value = account
    portfolio.equity.return_value = equity_dict if equity_dict is not None else {}
    portfolio.missing_price_instruments.return_value = list(missing)
    return SimpleNamespace(
        config=SimpleNamespace(
            position=SimpleNamespace(capital_mode=capital_mode, initial_capital=initial_capital),
            trading=SimpleNamespace(pairs=list(pairs)),
        ),
        _contexts={},
        _derive_instrument_id_for_pair=lambda _p: instrument_id,
        portfolio=portfolio,
        cache=cache,
        log=MagicMock(),
    )


def _money(value):
    return SimpleNamespace(free=SimpleNamespace(as_decimal=lambda: Decimal(value)))


# --- get_effective_capital ------------------------------------------------


def test_effective_capital_fixed_capital_returns_initial_capital():
    s = _strategy(capital_mode="fixed_capital", initial_capital=7000)
    assert EquityProvider(s).get_effective_capital() == Decimal("7000")


def test_effective_capital_compound_uses_actual_balance():
    s = _strategy(capital_mode="compound", balances={QUOTE: _money("8000")})
    assert EquityProvider(s).get_effective_capital() == Decimal("8000")


# --- fallback_capital ------------------------------------------------------


def test_fallback_capital_returns_config_initial_capital():
    s = _strategy(initial_capital=5000)
    assert EquityProvider(s).fallback_capital() == Decimal("5000")


# --- get_actual_balance ----------------------------------------------------


def test_actual_balance_uses_quote_currency():
    s = _strategy(balances={QUOTE: _money("8000")})
    assert EquityProvider(s).get_actual_balance() == Decimal("8000")


def test_actual_balance_no_pairs_returns_fallback():
    s = _strategy(pairs=(), initial_capital=5000)
    assert EquityProvider(s).get_actual_balance() == Decimal("5000")


def test_actual_balance_instrument_none_returns_fallback():
    s = _strategy(instrument=None, balances={QUOTE: _money("8000")}, initial_capital=5000)
    assert EquityProvider(s).get_actual_balance() == Decimal("5000")
    s.log.warning.assert_called()  # never silent


# --- get_risk_equity -------------------------------------------------------


def test_risk_equity_happy_returns_equity():
    eq_money = SimpleNamespace(as_decimal=lambda: Decimal("9500.50"))
    s = _strategy(balances={QUOTE: _money("8000")}, equity_dict={QUOTE: eq_money}, missing=())
    assert EquityProvider(s).get_risk_equity() == Decimal("9500.50")


def test_risk_equity_understated_falls_back_to_free():
    eq_money = SimpleNamespace(as_decimal=lambda: Decimal("9500"))
    s = _strategy(
        balances={QUOTE: _money("8000")}, equity_dict={QUOTE: eq_money}, missing=("BTC-USDT",)
    )
    assert EquityProvider(s).get_risk_equity() == Decimal("8000")
    s.log.warning.assert_called_once()  # never silent


def test_risk_equity_balance_exception_falls_back_to_fallback_capital():
    # The risk getter must survive the free-balance read raising, and fall back — never silently.
    s = _strategy(initial_capital=5000)
    s.portfolio.account.side_effect = RuntimeError("balance boom")
    assert EquityProvider(s).get_risk_equity() == Decimal("5000")
    s.log.warning.assert_called()


@pytest.mark.parametrize("mode", ["compound", "fixed_capital"])
@pytest.mark.parametrize(
    "balance", ["absent", "empty", "other", "error", "NaN", "Infinity", "-1", "0"]
)
def test_no_new_entry_on_unavailable_quote_funds_even_with_priced_equity(mode, balance):
    from custos_toolkit.signals.types import SignalDirection
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy

    s = _strategy(
        capital_mode=mode,
        initial_capital=10000,
        balances={QUOTE: _money("1000")},
        equity_dict={QUOTE: SimpleNamespace(as_decimal=lambda: Decimal("1000"))},
    )
    provider = s._equity_provider = EquityProvider(s)
    s._filter_coordinator = SimpleNamespace(
        check_global=lambda *_: True, check_pair=lambda *_: True
    )
    s._risk_control_coordinator = SimpleNamespace(
        check_risk_limits=lambda _: provider.get_risk_equity() > 0
    )

    def allowed():
        return NautilusTradingStrategy._entry_gates_pass(
            s,
            SimpleNamespace(pair="BTC-USDT"),
            SimpleNamespace(ts_event=1),
            SignalDirection.ENTER_LONG,
        )

    assert allowed()
    account = s.portfolio.account.return_value
    if balance == "absent":
        s.portfolio.account.return_value = None
    elif balance == "empty":
        account.balances.return_value = {}
    elif balance == "other":
        account.balances.return_value = {object(): _money("3000")}
    elif balance == "error":
        account.balances.side_effect = RuntimeError("unavailable")
    else:
        account.balances.return_value = {QUOTE: _money(balance)}
    assert not allowed()
    if mode == "compound":
        assert provider.get_effective_capital() == 0
    else:
        assert provider.get_effective_capital() == Decimal("10000")

    s.portfolio.account.return_value = account
    account.balances.side_effect = None
    account.balances.return_value = {QUOTE: _money("123.45")}
    assert allowed()
    if mode == "compound":
        assert provider.get_effective_capital() == Decimal("123.45")


def test_bad_free_balance_and_missing_mark_after_a_good_bar_do_not_break_risk_checks():
    s = _strategy(
        initial_capital=10000,
        balances={QUOTE: _money("1000")},
        equity_dict={QUOTE: SimpleNamespace(as_decimal=lambda: Decimal("900"))},
    )
    provider = EquityProvider(s)
    assert provider.get_risk_equity() == Decimal("900")
    s.portfolio.account.return_value.balances.return_value = {QUOTE: _money("NaN")}
    s.portfolio.missing_price_instruments.return_value = ["BTC-USDT"]
    assert provider.get_risk_equity() <= Decimal("900")
    assert not provider.is_risk_equity_reliable()
    assert provider.entry_balance() == 0


@pytest.mark.parametrize("size_type", ["fixed", "fixed_risk", "percentage"])
def test_losing_the_free_balance_before_sizing_never_sizes_from_config(size_type):
    from custos_toolkit_nautilus.adapter.coordinators import SizingCoordinator

    s = _strategy(initial_capital=10000, balances={QUOTE: _money("1000")})
    provider = EquityProvider(s)
    s._get_effective_capital = provider.get_effective_capital
    s.config.position.size_type = size_type
    s._order_calculator = SimpleNamespace(calculate_stop_loss=lambda *_: Decimal("99"))
    ctx = SimpleNamespace(instrument_id="BTC-USDT", indicators={})
    signal = SimpleNamespace(price=100, direction="long")
    assert provider.entry_balance() == Decimal("1000")
    s.portfolio.account.return_value.balances.return_value = {}
    assert SizingCoordinator(s).default_position_size(ctx, signal) == 0
