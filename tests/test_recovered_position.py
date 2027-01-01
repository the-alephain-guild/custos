"""A takeover must report one complete cycle, including partial exits and paid fees."""

import sqlite3
from dataclasses import replace
from decimal import Decimal

import pytest

from custos.cli._daemon import _runner_fact_authority
from custos.core.order_reservation_boundary import fill_source_id
from custos.core.platform_execution_history import (
    _run_id,
    capture_platform_history,
    current_position_fills,
    install_platform_history,
    remember_platform_history_grant,
)
from custos.core.recovered_position import recovered_cycle
from custos.core.runner_fact import RunnerFactContractError
from custos.core.runtime_authority import RuntimeAuthorityError, RuntimeStorageUnavailable
from custos.core.takeover_state import OpenLot, TakeoverBooks
from tests.test_live_admission_runtime import live_command
from tests.test_nt_trading_node_host import _FactCapabilityReceipt

INSTRUMENT = "BTCUSDT-PERP.BINANCE"


def trade(index, side, quantity, price, fee="0.02"):
    return dict(
        venue="binance",
        instrument=INSTRUMENT,
        currency="USDT",
        client_order_id=f"order-{index}",
        venue_trade_id=str(index),
        occurred_at=f"2026-12-31T23:59:0{index}Z",
        side=side,
        quantity=quantity,
        price=price,
        fee=fee,
    )


def cycle(short=False):
    entry, exit_side = ("sell", "buy") if short else ("buy", "sell")
    fills = [
        trade(1, entry, "2", "100"),
        trade(2, exit_side, "0.5", "106"),
        trade(3, entry, "0.5", "104", "-0.01"),
        trade(4, exit_side, "2", "101"),
    ]
    lots = (
        OpenLot("position", INSTRUMENT, "order-1", entry, Decimal("1.5")),
        OpenLot("position", INSTRUMENT, "order-3", entry, Decimal("0.5")),
    )
    booked = frozenset(fill_source_id("venue", str(index)) for index in (1, 2, 3))
    books = TakeoverBooks((), lots, {}, booked, "strategy")
    return fills, books


def result(fills, books):
    return recovered_cycle(
        fills,
        books,
        position="position",
        instrument=INSTRUMENT,
        venue="binance",
        currency="USDT",
        closing_order="order-4",
        closed_at="2026-12-31T23:59:04Z",
    )


@pytest.mark.parametrize(("short", "expected"), [(False, "2.95"), (True, "-3.05")])
def test_complete_result_includes_pre_restart_partial_exit_and_rebate(short, expected):
    fills, books = cycle(short)
    closed = result(fills, books)
    assert closed.opening_order == "order-1"
    assert closed.opened_at == fills[0]["occurred_at"]
    assert closed.net == Decimal(expected)


@pytest.mark.parametrize(
    ("index", "field", "changed"),
    [
        (0, "venue", "other"),
        (0, "instrument", "ETHUSDT-PERP.BINANCE"),
        (0, "currency", "USDC"),
        (1, "fee_currency", "BNB"),
        (1, "venue_trade_id", "1"),
        (1, "quantity", "2"),
        (1, "quantity", "2.5"),
        (1, "occurred_at", "2026-12-29T04:02:05Z"),
        (2, "fee", "NaN"),
        (2, "price", "0"),
        (2, "quantity", "0.4"),
        (2, "client_order_id", "unrelated"),
        (3, "quantity", "1.5"),
        (3, "client_order_id", "other-close"),
        (3, "occurred_at", "2026-12-31T23:59:06Z"),
    ],
)
def test_conflicting_trade_cannot_supply_a_recovered_result(index, field, changed):
    fills, books = cycle()
    fills[index][field] = changed
    with pytest.raises(RunnerFactContractError):
        result(fills, books)


def test_incomplete_or_reordered_book_cannot_supply_a_recovered_result():
    fills, books = cycle()
    with pytest.raises(RunnerFactContractError):
        result(fills[1:], books)
    with pytest.raises(RunnerFactContractError):
        result(fills, replace(books, booked=books.booked - {fill_source_id("venue", "2")}))
    with pytest.raises(RunnerFactContractError):
        result(fills, replace(books, lots=(replace(books.lots[0], position_id="other"),)))


def test_only_this_generation_since_the_previous_close_can_supply_fills():
    from contextlib import closing
    from uuid import uuid4

    verified = live_command()[2]
    cap = _FactCapabilityReceipt()
    cap.runner_id = verified.command.runner_id
    authority = _runner_fact_authority(cap, verified)
    with closing(sqlite3.connect(":memory:")) as connection:
        install_platform_history(connection)
        remember_platform_history_grant(connection, verified.command, "f" * 64)

        def emit(kind, **data):
            capture_platform_history(
                connection,
                authority,
                [dict(kind=kind, event_id=str(uuid4()), **data)],
                process_generation=1,
            )

        emit("execution_fill", **trade(0, "buy", "1", "98"))
        emit("position_closed")
        fills, _ = cycle()
        for fill in fills:
            emit("execution_fill", **fill)
        assert current_position_fills(connection, authority) == fills
        with pytest.raises(RuntimeStorageUnavailable):
            current_position_fills(
                connection, replace(authority, generation=authority.generation + 1)
            )
        emit("RunnerFillCorrectionFact.v1")
        with pytest.raises(RuntimeAuthorityError):
            current_position_fills(connection, authority)
        connection.execute(
            "DELETE FROM execution_history_event WHERE run_id=? AND sequence=3",
            (str(_run_id(authority)),),
        )
        with pytest.raises(RuntimeStorageUnavailable):
            current_position_fills(connection, authority)


def test_only_the_recovered_cycle_uses_history_and_replays_exactly():
    from datetime import datetime
    from types import SimpleNamespace
    from unittest.mock import Mock

    from custos.core.runner_fact_producer import RunnerFactEventBridge
    from tests.test_runner_fact_store import _authority

    class PositionClosed:
        instrument_id = INSTRUMENT
        currency = "USDT"
        event_id = "first"
        position_id = "position"
        opening_order_id = "synthetic"
        closing_order_id = "order-4"
        ts_opened = datetime.fromisoformat("2026-12-31T23:59:03Z")
        ts_closed = datetime.fromisoformat("2026-12-31T23:59:04Z")
        realized_pnl = "1.7"

    emitter = Mock()
    authority = replace(_authority(), trading_mode="live")
    deployment = SimpleNamespace(authority=authority, venue="binance", currency="USDT")
    bridge = RunnerFactEventBridge(emitter=emitter, deployment=deployment)
    fills, books = cycle()
    bridge.bind_recovered_position(books)
    close = PositionClosed()
    emitter.current_position_fills.return_value = []
    with pytest.raises(RunnerFactContractError):
        bridge._on_position_event(close)
    emitter.emit_sync.assert_not_called()
    emitter.current_position_fills.return_value = fills
    bridge._on_position_event(close)
    original = emitter.emit_sync.call_args
    (fact,) = original.args[1]
    assert fact["realized_pnl"] == "2.95"
    assert fact["opened_at"] == fills[0]["occurred_at"]
    emitter.current_position_fills.side_effect = AssertionError("unexpected second history read")
    bridge._on_position_event(close)
    assert emitter.emit_sync.call_args == original
    close.realized_pnl = "1.8"
    with pytest.raises(RunnerFactContractError, match="replayed position close changed"):
        bridge._on_position_event(close)
    assert emitter.emit_sync.call_count == 2
    close.event_id = "next"
    close.opening_order_id = "next-entry"
    bridge._on_position_event(close)
    (next_fact,) = emitter.emit_sync.call_args.args[1]
    assert next_fact["realized_pnl"] == "1.8"
    assert next_fact["position_id"] != fact["position_id"]
