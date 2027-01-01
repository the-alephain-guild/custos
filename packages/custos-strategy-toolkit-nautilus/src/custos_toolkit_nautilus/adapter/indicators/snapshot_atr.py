"""Persist the native simple ATR used by the per-pair risk checks."""

from __future__ import annotations

import math
from collections import deque

from nautilus_trader.indicators import AverageTrueRange
from nautilus_trader.model import Bar, BarType


class SnapshotAverageTrueRange:
    """Keep the last period of true ranges plus the preceding close.

    The native default is a *simple* moving average. Replaying the last
    period + 1 bars into that same implementation reconstructs every input
    in its window, including a gap at the start of the window. A Wilder or
    exponential average would need different state.
    """

    def __init__(self, period: int, bar_type: BarType) -> None:
        self._period = period
        self._bar_type = str(bar_type)
        self._native = AverageTrueRange(period)
        self._window: deque[tuple[float, float, float]] = deque(maxlen=period + 1)

    @property
    def initialized(self) -> bool:
        return self._native.initialized

    @property
    def has_inputs(self) -> bool:
        return self._native.has_inputs

    @property
    def value(self) -> float:
        return self._native.value

    def handle_bar(self, bar: Bar) -> None:
        if str(bar.bar_type) != self._bar_type:
            raise ValueError("ATR bar type differs")
        self._native.handle_bar(bar)
        self._window.append((bar.high.as_double(), bar.low.as_double(), bar.close.as_double()))

    def reset(self) -> None:
        self._native.reset()
        self._window.clear()

    def to_snapshot(self) -> dict[str, object]:
        return {
            "version": 1,
            "period": self._period,
            "bar_type": self._bar_type,
            "bars": [list(row) for row in self._window],
            "value": self.value,
        }

    def from_snapshot(self, state: object) -> None:
        if self.has_inputs:
            raise ValueError("ATR restore requires a fresh indicator")
        if (
            not isinstance(state, dict)
            or set(state) != {"version", "period", "bar_type", "bars", "value"}
            or type(state["version"]) is not int
            or state["version"] != 1
            or type(state["period"]) is not int
            or state["period"] != self._period
            or state["bar_type"] != self._bar_type
        ):
            raise ValueError("ATR snapshot identity differs")
        bars = state["bars"]
        if not isinstance(bars, list) or len(bars) not in (self._period, self._period + 1):
            raise ValueError("ATR snapshot has no complete window")
        # Build privately. A malformed bar must not leave a partly warmed
        # indicator for the normal historical warmup path.
        candidate = AverageTrueRange(self._period)
        window: deque[tuple[float, float, float]] = deque(maxlen=self._period + 1)
        for row in bars:
            if not isinstance(row, list) or len(row) != 3 or not all(_finite(v) for v in row):
                raise ValueError("invalid ATR bar")
            high, low, close = (float(v) for v in row)
            if not low <= close <= high:
                raise ValueError("inconsistent ATR bar")
            candidate.update_raw(high, low, close)
            window.append((high, low, close))
        if (
            not candidate.initialized
            or not _finite(state["value"])
            or candidate.value != state["value"]
        ):
            raise ValueError("ATR reconstruction differs")
        self._native = candidate
        self._window = window


def _finite(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False
