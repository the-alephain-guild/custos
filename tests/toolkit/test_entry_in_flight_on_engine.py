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

from nautilus_trader.execution import StaticLatencyModel  # noqa: E402

from tests.toolkit.test_protective_checkpoint_on_engine import _engine, _strategy  # noqa: E402
from tests.toolkit.test_protective_quarantine_on_engine import _bars  # noqa: E402
from tests.toolkit.test_protective_slots_on_engine import _HOUR_NS, _enter  # noqa: E402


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
