"""The risk ATR follows the same native implementation across a checkpoint."""

import json

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter.indicators.snapshot_atr import SnapshotAverageTrueRange
from nautilus_trader.indicators import AverageTrueRange
from nautilus_trader.model import Bar, BarType, Price, Quantity

BARS = BarType.from_str("BTCUSDT-PERP.BINANCE-1-MINUTE-LAST-EXTERNAL")


def bar(n):
    # Abrupt gaps force the oldest true range to use the preceding close.
    mid = 10000 + ((n * 29) % 31) * 8
    stamp = 1_700_000_000_000_000_000 + n * 60_000_000_000
    prices = [Price.from_str(f"{mid + off}.35") for off in (0, 3, -1, 2)]
    return Bar(BARS, *prices, Quantity.from_int(3), stamp, stamp)


def checkpoint(period=14, count=90):
    item = SnapshotAverageTrueRange(period, BARS)
    for n in range(count):
        item.handle_bar(bar(n))
    return json.loads(json.dumps(item.to_snapshot()))


@pytest.mark.parametrize("period,count", [(1, 1), (3, 3), (14, 14), (14, 15), (14, 90), (33, 140)])
def test_replaying_a_bounded_window_matches_the_uninterrupted_native_atr(period, count):
    native = AverageTrueRange(period)
    original = SnapshotAverageTrueRange(period, BARS)
    for n in range(count):
        b = bar(n)
        native.handle_bar(b)
        original.handle_bar(b)
        assert native.value == original.value
        assert native.initialized == original.initialized
    data = checkpoint(period, count)
    assert len(data["bars"]) == min(period + 1, count)
    item = SnapshotAverageTrueRange(period, BARS)
    item.from_snapshot(data)
    assert item.has_inputs and item.initialized
    assert item.value == native.value
    for n in range(count, count + 3 * period):
        b = bar(n)
        native.handle_bar(b)
        item.handle_bar(b)
        assert item.value == native.value
    item.reset()
    assert not item.has_inputs and not item.initialized
    assert item.to_snapshot()["bars"] == []


@pytest.mark.parametrize(
    "problem",
    [
        "bar_type",
        "period",
        "version",
        "short",
        "overlong",
        "boolean",
        "nonfinite",
        "close",
        "wrong_value",
        "unexpected",
    ],
)
def test_partial_or_foreign_restore_cannot_open_the_warmup_gate(problem):
    item = SnapshotAverageTrueRange(14, BARS)
    state = checkpoint()
    if problem == "bar_type":
        state["bar_type"] = str(BARS).replace("BTC", "ETH")
    elif problem == "period":
        state["period"] = 15
    elif problem == "version":
        state["version"] = True
    elif problem == "short":
        state = checkpoint(count=13)
    elif problem == "overlong":
        state["bars"].append(state["bars"][-1])
    elif problem == "unexpected":
        state["trusted"] = True
    elif problem == "wrong_value":
        state["value"] += 1
    else:
        state["bars"][-1][2] = {"boolean": True, "nonfinite": float("inf"), "close": 0}[problem]
    with pytest.raises(ValueError):
        item.from_snapshot(state)
    assert not item.has_inputs and not item.initialized
    item.from_snapshot(checkpoint())
    assert item.initialized


def test_a_snapshot_cannot_overwrite_an_indicator_already_receiving_bars():
    item = SnapshotAverageTrueRange(14, BARS)
    item.handle_bar(bar(1))
    before = item.to_snapshot()
    with pytest.raises(ValueError):
        item.from_snapshot(checkpoint())
    assert item.to_snapshot() == before
