"""Where ``sl_tp_mode: strategy`` may be deployed, and what the other exchange-stop modes
say where nothing has been measured.

A runner stopping a margin account sends nothing but cancels and reduce-only orders once a
newer signed command is there. Whether a venue accepts a reduce-only close while stops
rest is measured per venue and registered. ``strategy`` is refused at its declaration on a
testnet or live venue not registered, before anything reaches the venue; ``exchange``,
``hybrid`` and ``native_trailing`` start and log one warning. Every key here comes from
the strategy's own declaration, connector and position mode.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter.protective_replacement import (  # noqa: E402
    RunEnvironment,
    VenueCapabilityNotRegistered,
)

from tests.toolkit._shutdown_engine import Recorded, mode_config  # noqa: E402
from tests.toolkit.test_protective_checkpoint_on_engine import _engine  # noqa: E402
from tests.toolkit.test_protective_quarantine_on_engine import _bars  # noqa: E402
from tests.toolkit.test_protective_slots_on_engine import _PRICES  # noqa: E402

_UNMEASURED = "venue_close_with_stops_unmeasured"
_EXCHANGE_STOP_MODES = ("exchange", "hybrid", "native_trailing")


def _strategy(tmp_path: Path, mode: str, **config) -> Recorded:
    directory = tmp_path / f"{mode}-{len(list(tmp_path.iterdir()))}"
    directory.mkdir()
    return Recorded(mode_config(directory, mode, **config), {}, _PRICES, {})


def _declare(strategy: Recorded, environment: str | None) -> None:
    if environment is None:
        return
    if environment == "backtest":
        strategy.declare_run_environment(environment, use_reduce_only=True)
    else:
        strategy.declare_run_environment(environment)


# ---- sl_tp_mode: strategy ----------------------------------------------------------------


def test_strategy_mode_deploys_where_the_close_was_measured(tmp_path) -> None:
    strategy = _strategy(tmp_path, "strategy")
    strategy.declare_run_environment("testnet")
    assert strategy.run_declaration is not None
    assert strategy.run_declaration.environment is RunEnvironment.TESTNET


@pytest.mark.parametrize(
    ("environment", "config", "described"),
    [
        ("live", {}, "connector=binance_perpetual account=margin mode=one-way run=live"),
        (
            "testnet",
            {"connector": "okx_perpetual"},
            "connector=okx_perpetual account=margin mode=one-way run=testnet",
        ),
        (
            "testnet",
            {"position_mode": "HEDGE"},
            "connector=binance_perpetual account=margin mode=hedge run=testnet",
        ),
    ],
)
def test_strategy_mode_is_refused_at_its_declaration_where_nothing_was_measured(
    tmp_path, environment, config, described
) -> None:
    strategy = _strategy(tmp_path, "strategy", **config)
    with pytest.raises(VenueCapabilityNotRegistered) as refused:
        strategy.declare_run_environment(environment)
    assert refused.value.key.describe() == described
    assert described in str(refused.value)
    assert isinstance(refused.value, Exception)
    # A refused declaration is not kept: nothing is half declared.
    assert strategy.run_declaration is None


def test_a_refused_declaration_leaves_the_strategy_free_to_declare_again(tmp_path) -> None:
    strategy = _strategy(tmp_path, "strategy")
    with pytest.raises(VenueCapabilityNotRegistered):
        strategy.declare_run_environment("live")
    strategy.declare_run_environment("testnet")
    assert strategy.run_declaration.environment is RunEnvironment.TESTNET


@pytest.mark.parametrize("environment", ["backtest", "sandbox", None])
def test_strategy_mode_is_not_looked_up_off_testnet_and_live(tmp_path, environment) -> None:
    strategy = _strategy(tmp_path, "strategy")
    _declare(strategy, environment)
    expected = None if environment is None else RunEnvironment(environment)
    actual = None if strategy.run_declaration is None else strategy.run_declaration.environment
    assert actual is expected


def test_the_refusal_comes_before_the_strategy_starts(tmp_path) -> None:
    """Nothing runs that could reach the venue: the strategy has not started, and a node
    built after the refusal never sees this declaration."""
    strategy = _strategy(tmp_path, "strategy")
    with pytest.raises(VenueCapabilityNotRegistered):
        strategy.declare_run_environment("live")
    assert strategy._started is False
    assert list(strategy._contexts) == []


# ---- the other modes that rest a stop on the venue ---------------------------------------


@pytest.mark.parametrize("mode", _EXCHANGE_STOP_MODES)
@pytest.mark.parametrize(
    ("environment", "config", "warned"),
    [
        ("live", {}, True),
        ("testnet", {"connector": "okx_perpetual"}, True),
        ("testnet", {"position_mode": "HEDGE"}, True),
        ("testnet", {}, False),
        ("testnet", {"connector": "binance"}, False),
        ("backtest", {}, False),
        ("sandbox", {}, False),
        (None, {}, False),
    ],
)
def test_the_exchange_stop_modes_deploy_and_say_where_nothing_was_measured(
    tmp_path, mode, environment, config, warned
) -> None:
    strategy = _strategy(tmp_path, mode, trailing_pct="0.01", **config)
    _declare(strategy, environment)  # never refused
    strategy._startup_validator.warn_close_with_stops_unmeasured()
    lines = strategy.lines("warning", _UNMEASURED)
    if not warned:
        assert lines == []
        return
    assert len(lines) == 1
    key = strategy._close_capability_key(strategy.run_declaration, margin_account=True)
    assert f"venue={key.describe()}" in lines[0]
    assert f"sl_tp_mode={mode}" in lines[0]
    if environment == "live":
        assert "leave live protective stops in place" in lines[0]
    else:
        assert "distinct reduce-only closes" in lines[0]


def test_tick_mode_is_neither_refused_nor_warned_about(tmp_path) -> None:
    strategy = _strategy(tmp_path, "tick")
    strategy.declare_run_environment("live")
    strategy._startup_validator.warn_close_with_stops_unmeasured()
    assert strategy.lines("warning", _UNMEASURED) == []


def test_the_warning_is_said_by_the_start_itself(tmp_path) -> None:
    """The start's configuration check (its last step) says it once, and the strategy runs."""
    strategy = _strategy(tmp_path, "exchange")
    strategy.declare_run_environment("live")
    engine = _engine(strategy, _bars(3))
    try:
        engine.run()
        assert strategy._started
        assert len(strategy.lines("warning", _UNMEASURED)) == 1
    finally:
        engine.dispose()
