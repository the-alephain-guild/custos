"""New risk is paused by reasons, each kept by where it came from.

A strategy-wide pause is the set of reasons being non-empty. Lifting one reason
leaves the others; ``resume()`` lifts only what it lifted before (an operator's pause
and the pauses after refused orders), never a quarantined instrument or a checkpoint
that cannot be written.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler
from custos_toolkit_nautilus.adapter.strategy_core import (
    BlockReason,
    BlockReasons,
    NautilusStrategyCore,
)
from nautilus_trader.model import InstrumentId

from tests.toolkit._protective_harness import fill_entry, reject, slot_harness, stops

_A = InstrumentId.from_str("BTCUSDT-PERP.BINANCE")
_B = InstrumentId.from_str("ETHUSDT-PERP.BINANCE")


def test_no_reason_pauses_nothing() -> None:
    assert not BlockReasons()


def test_lifting_one_instruments_reason_leaves_anothers() -> None:
    reasons = BlockReasons()
    reasons.add(BlockReason.QUARANTINED, _A)
    reasons.add(BlockReason.PERSISTENCE_UNAVAILABLE)
    reasons.discard(BlockReason.PERSISTENCE_UNAVAILABLE)
    assert reasons
    assert reasons.active() == frozenset({(BlockReason.QUARANTINED, str(_A))})


def test_a_reason_is_lifted_only_for_the_instrument_it_was_given_for() -> None:
    reasons = BlockReasons()
    reasons.add(BlockReason.REJECTIONS, _A)
    reasons.add(BlockReason.REJECTIONS, _B)
    reasons.discard(BlockReason.REJECTIONS, _A)
    assert reasons.active() == frozenset({(BlockReason.REJECTIONS, str(_B))})


def test_what_resume_lifts_and_what_it_keeps() -> None:
    reasons = BlockReasons()
    for reason, instrument in [
        (BlockReason.MANUAL, None),
        (BlockReason.REJECTIONS, _A),
        (BlockReason.UNRECLAIMED, _A),
        (BlockReason.QUARANTINED, _B),
        (BlockReason.PERSISTENCE_UNAVAILABLE, None),
    ]:
        reasons.add(reason, instrument)
    reasons.clear_resumable()
    assert reasons.active() == frozenset(
        {(BlockReason.QUARANTINED, str(_B)), (BlockReason.PERSISTENCE_UNAVAILABLE, None)}
    )


def test_resume_keeps_a_quarantine_and_an_unwritable_checkpoint() -> None:
    """What ``resume()`` does once the engine has resumed the strategy. (The engine's
    own resume cannot be driven from a backtest: it refuses the transition while a
    run is going and after it.)"""
    core = NS(_block_reasons=BlockReasons())
    for reason, instrument in [
        (BlockReason.MANUAL, None),
        (BlockReason.REJECTIONS, _A),
        (BlockReason.QUARANTINED, _B),
        (BlockReason.PERSISTENCE_UNAVAILABLE, None),
    ]:
        NautilusStrategyCore.pause(core, reason, instrument)
    NautilusStrategyCore._lift_on_resume(core)
    assert core._block_reasons.active() == frozenset(
        {(BlockReason.QUARANTINED, str(_B)), (BlockReason.PERSISTENCE_UNAVAILABLE, None)}
    )
    NautilusStrategyCore.lift_block(core, BlockReason.PERSISTENCE_UNAVAILABLE)
    NautilusStrategyCore.lift_block(core, BlockReason.QUARANTINED, _B)
    assert not core._block_reasons


def test_a_paused_bar_reaches_no_decision() -> None:
    core = NS(
        _block_reasons=BlockReasons(),
        _shutdown_position_policy=None,
        _on_bar_risk_hygiene=MagicMock(),
        on_core_bar=MagicMock(),
        _log_error=MagicMock(),
    )
    core._block_reasons.add(BlockReason.QUARANTINED, _A)
    NautilusStrategyCore.on_bar(core, object())
    core._on_bar_risk_hygiene.assert_called_once()
    core.on_core_bar.assert_not_called()


def test_a_slot_refused_again_and_again_pauses_for_its_instrument() -> None:
    h = slot_harness()
    fill_entry(h, "1")
    for _ in range(3):
        reject(h, stops(h)[-1])
        h.now_ns += 31_000_000_000
        h._protective_stops.maintain(h.ctx)
    h.pause.assert_called_once_with(BlockReason.REJECTIONS, h.ctx.instrument_id)


def test_a_rejected_tracked_stop_pauses_for_its_instrument() -> None:
    h = slot_harness()
    h._mode = NS(uses_strategy_stops=False)
    h.ctx.order_tracker.add_sl_order("SL-1", Decimal("1"))
    h.orders["SL-1"] = NS(client_order_id="SL-1", is_closed=True, is_open=False)
    OrderReconciler(h).handle_order_rejected(
        NS(instrument_id=h.instrument.id, client_order_id="SL-1", reason="refused")
    )
    h.pause.assert_called_once_with(BlockReason.REJECTIONS, h.ctx.instrument_id)


def test_an_unreclaimed_position_pauses_for_its_instrument() -> None:
    h = slot_harness()
    h._protective_stops.mark_unreclaimed(h.ctx, "nothing rests for it")
    h.pause.assert_called_once_with(
        BlockReason.UNRECLAIMED, h.ctx.instrument_id, "nothing rests for it"
    )
