"""Which configurations rest a stop on the venue for every position they open.

A runner preserving the positions at a stop waits for those stops before it confirms the
stop, so the answer must be what the strategy actually does: a configuration that places
no stop says so. The engine runs below show that each answer is what the venue sees after
an entry fills.
"""

from __future__ import annotations

import pytest

pytest.importorskip("nautilus_trader")

from tests.toolkit._shutdown_engine import Recorded, mode_config, stops  # noqa: E402
from tests.toolkit.test_protective_checkpoint_on_engine import _engine  # noqa: E402
from tests.toolkit.test_protective_quarantine_on_engine import _bars  # noqa: E402
from tests.toolkit.test_protective_slots_on_engine import _PRICES, _enter  # noqa: E402

# (mode, stop-loss method, native trailing_pct) -> rests a stop on the venue.
MATRIX = [
    ("tick", "fixed", None, False),
    ("tick", "none", None, False),
    ("strategy", "fixed", None, True),
    ("strategy", "none", None, True),
    ("hybrid", "fixed", None, True),
    ("hybrid", "none", None, True),
    ("exchange", "fixed", None, True),
    ("exchange", "atr", None, True),
    ("exchange", "none", None, False),
    ("exchange", "trailing", None, False),
    ("exchange", "indicator", None, False),
    ("native_trailing", "fixed", "0.01", True),
    ("native_trailing", "fixed", "0.001", True),
    ("native_trailing", "fixed", "0.10", True),
    ("native_trailing", "fixed", "0.0005", False),
    ("native_trailing", "fixed", "0.2", False),
]


@pytest.mark.parametrize(("mode", "method", "trailing_pct", "rests"), MATRIX)
def test_the_answer_follows_the_configuration(tmp_path, mode, method, trailing_pct, rests) -> None:
    config = mode_config(tmp_path, mode, stop_method=method, trailing_pct=trailing_pct)
    strategy = Recorded(config, {}, _PRICES, {})
    assert strategy.rests_exchange_protection() is rests


@pytest.mark.parametrize(
    ("mode", "method", "trailing_pct", "rests"),
    [row for row in MATRIX if row[0] != "strategy"],
)
def test_the_answer_is_what_an_entry_leaves_at_the_venue(
    tmp_path, mode, method, trailing_pct, rests
) -> None:
    """An entry fills; a stop rests on the venue exactly where the answer says one does."""
    config = mode_config(tmp_path, mode, stop_method=method, trailing_pct=trailing_pct)
    seen: dict = {}

    def look(s, ctx) -> None:
        seen["held"] = bool(s.cache.positions_open(instrument_id=ctx.instrument_id))
        seen["stops"] = len(stops(s, ctx))

    # An ATR-priced stop waits for its indicator: the entry comes after warmup, and the
    # look at the end of the run.
    strategy = Recorded(config, {0: _enter("600")}, _PRICES, {22: look})
    engine = _engine(strategy, _bars(26))
    try:
        engine.run()
    finally:
        engine.dispose()
    assert seen["held"], "the entry filled"
    assert (seen["stops"] > 0) is rests
    assert strategy.rests_exchange_protection() is rests
