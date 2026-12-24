"""Owner-declared shutdown position disposition for toolkit strategies."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter.coordinators import (  # noqa: E402
    CheckpointKeeper,
    PairContextCoordinator,
)
from custos_toolkit_nautilus.adapter.coordinators.shutdown_repair import (  # noqa: E402
    ShutdownRepair,
)
from custos_toolkit_nautilus.adapter.strategy_core import (  # noqa: E402
    BlockReason,
    BlockReasons,
    NautilusStrategyCore,
)
from custos_toolkit_nautilus.adapter.trading_strategy import (  # noqa: E402
    NautilusTradingStrategy,
)


def test_prepare_shutdown_freezes_bar_hygiene_and_new_decisions() -> None:
    strategy = SimpleNamespace(
        _shutdown_position_policy=None,
        _block_reasons=BlockReasons(),
        _on_bar_risk_hygiene=MagicMock(),
        _on_bar_in_shutdown=MagicMock(),
        on_core_bar=MagicMock(),
        _log_error=MagicMock(),
    )
    bar = object()

    NautilusStrategyCore.prepare_shutdown(strategy, "flatten")
    NautilusStrategyCore.on_bar(strategy, bar)

    strategy._on_bar_in_shutdown.assert_called_once_with(bar)
    strategy._log_error.assert_not_called()

    assert strategy._shutdown_position_policy == "flatten"
    assert strategy._block_reasons.active() == frozenset({(BlockReason.MANUAL, None)})
    strategy._on_bar_risk_hygiene.assert_not_called()
    strategy.on_core_bar.assert_not_called()


@pytest.mark.parametrize(
    ("declared", "then"), [("flatten", "preserve"), ("preserve", "preserve"), (None, None)]
)
def test_a_flatten_given_up_goes_on_as_a_preserving_shutdown(declared, then) -> None:
    strategy = SimpleNamespace(
        _shutdown_position_policy=declared,
        _block_reasons=BlockReasons(),
        prepare_shutdown=lambda policy: NautilusStrategyCore.prepare_shutdown(strategy, policy),
    )

    NautilusStrategyCore.shutdown_incomplete(strategy)

    assert strategy._shutdown_position_policy == then
    # Lifted by an operator meanwhile or not, the pause is there after a flatten.
    assert bool(strategy._block_reasons) is (declared == "flatten")


def _stop_stub(tmp_path, position_policy: str):
    instrument_id = "BTCUSDT-PERP.BINANCE"
    context = SimpleNamespace(instrument_id=instrument_id, bar_type="bar-type")
    entry = SimpleNamespace(client_order_id="entry", is_reduce_only=False)
    protection = SimpleNamespace(client_order_id="protection", is_reduce_only=True)
    strategy = SimpleNamespace(
        _shutdown_position_policy=position_policy,
        _contexts={"BTC-USDT": context},
        cache=SimpleNamespace(
            orders_open=MagicMock(return_value=[entry, protection]),
            orders_inflight=MagicMock(return_value=[]),
            orders_emulated=MagicMock(return_value=[]),
        ),
        cancel_order=MagicMock(),
        cancel_all_orders=MagicMock(),
        unsubscribe_bars=MagicMock(),
        unsubscribe_trades=MagicMock(),
        unsubscribe_quotes=MagicMock(),
        _get_tick_monitoring_config=MagicMock(return_value=None),
        on_strategy_stop=MagicMock(),
        _ready_file=str(tmp_path / "ready"),
        _ready=True,
        log=SimpleNamespace(info=MagicMock(), warning=MagicMock()),
    )
    strategy._pair_context_coordinator = PairContextCoordinator(strategy)
    strategy._checkpoint = CheckpointKeeper(strategy)
    strategy._shutdown_repair = ShutdownRepair(strategy)
    strategy._spot_release = MagicMock()
    strategy._unprotected = MagicMock()
    strategy._kept_of = lambda _instrument_id: []
    strategy._cancel_all_but_kept = lambda instrument_id: (
        NautilusTradingStrategy._cancel_all_but_kept(strategy, instrument_id)
    )
    return strategy, entry, protection


def test_preserve_shutdown_cancels_entry_but_keeps_reduce_only_protection(tmp_path) -> None:
    strategy, entry, _protection = _stop_stub(tmp_path, "preserve")

    NautilusTradingStrategy.on_stop(strategy)

    strategy.cancel_order.assert_called_once_with(entry)
    strategy.cancel_all_orders.assert_not_called()
    assert strategy._ready is False


def test_flatten_shutdown_retains_full_cancel_cleanup(tmp_path) -> None:
    strategy, _entry, _protection = _stop_stub(tmp_path, "flatten")

    NautilusTradingStrategy.on_stop(strategy)

    strategy._spot_release.clear.assert_called_once_with()
    assert strategy._unprotected.clear.call_count == len(strategy._contexts) > 0
    strategy.cancel_all_orders.assert_called_once_with("BTCUSDT-PERP.BINANCE")
    strategy.cancel_order.assert_not_called()
