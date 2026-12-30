"""A preserved stop must still be there before new exposure is allowed."""

from decimal import Decimal
from types import SimpleNamespace

import pytest

pytest.importorskip("nautilus_trader")
from custos.engines.nautilus.binance_account_reader import BinanceAccountReader
from custos.engines.nautilus.host import NtTradingNodeHost
from tests.engines.nautilus.test_binance_account_reader import Venue, algo, order, trade
from tests.test_binance_position_takeover import (
    ENTRY,
    INSTANCE_A,
    INSTRUMENT,
    POSITION,
    RUNNING,
    STOP,
    Books,
    Node,
    on_node,
    venue_id,
)


def cache_stop():
    return SimpleNamespace(
        instrument_id=INSTRUMENT,
        client_order_id=STOP,
        venue_order_id="5",
        side="SELL",
        order_type="STOP_MARKET",
        is_reduce_only=True,
        is_pending_cancel=False,
        is_pending_update=False,
        is_quote_quantity=False,
        leaves_qty=Decimal("0.03"),
        trigger_price=Decimal("90"),
    )


def engine(orders, requires_stop=True):
    host = NtTradingNodeHost()
    position = SimpleNamespace(
        id=POSITION, instrument_id=INSTRUMENT, is_long=True, quantity=Decimal("0.03")
    )
    cache = SimpleNamespace(positions_open=lambda: [position], orders_open=lambda **_: orders)
    strategy = SimpleNamespace(rests_exchange_protection=lambda: requires_stop)
    host._active_nodes[str(INSTANCE_A)] = SimpleNamespace(cache=cache, strategies=(strategy,))
    return host


def venue_reading(change=None, *, duplicate=False):
    conditional = algo("NEW", clientAlgoId=venue_id(STOP), quantity="0.03")
    if change:
        conditional.update(change)
    reader = Venue(
        openOrders=[order("NEW", clientOrderId=venue_id(STOP))] if duplicate else [],
        openAlgoOrders=[] if conditional["algoStatus"] == "CANCELED" else [conditional],
        algoOrder=conditional,
        order=order(clientOrderId=venue_id(ENTRY), origQty="0.03", filled="0.03"),
        userTrades=[trade(1, "0.03", realizedPnl="0")],
    )
    reader.answers["/fapi/v3/account"]["positions"] = [
        {"symbol": "BTCUSDT", "positionSide": "BOTH", "positionAmt": "0.03"}
    ]
    return BinanceAccountReader(reader)


async def differences(path, reader, orders, requires_stop=True):
    books = Books(path / "state.sqlite3", filled="0.03")
    node = Node()
    service = on_node(books, reader, node)
    service._host = engine(orders, requires_stop)
    return await service.differences(**RUNNING)


@pytest.mark.parametrize(
    "change",
    [
        {"algoStatus": "CANCELED"},
        {"quantity": "0.02"},
        {"side": "BUY"},
        {"triggerPrice": "80"},
        {"triggerPrice": "0"},
        {"quantity": "0"},
        {"reduceOnly": False},
        {"algoId": 99},
        {"orderType": "TAKE_PROFIT_MARKET"},
    ],
)
async def test_correct_position_but_stop_missing_or_changed_at_venue(tmp_path, change):
    assert await differences(tmp_path, venue_reading(change), [cache_stop()]) == (
        "position_protection_unconfirmed",
    )


async def test_stop_matches_on_both_sides(tmp_path):
    assert await differences(tmp_path, venue_reading(), [cache_stop()]) == ()


async def test_order_missing_from_the_engine(tmp_path):
    assert await differences(tmp_path, venue_reading(), []) == ("position_protection_unconfirmed",)


async def test_does_not_add_an_exchange_stop_rule_to_a_strategy_without_one(tmp_path):
    assert await differences(tmp_path, venue_reading({"algoStatus": "CANCELED"}), [], False) == ()


async def test_ambiguous_client_id_cannot_prove_coverage(tmp_path):
    assert await differences(tmp_path, venue_reading(duplicate=True), [cache_stop()]) == (
        "position_protection_unconfirmed",
    )


@pytest.mark.parametrize(
    ("filled", "left"),
    [
        ("0.01", Decimal("0.03")),
        ("0.04", None),
        ("0.000000000000000000000000000000001", None),
    ],
)
def test_ordinary_stop_can_only_cover_an_exact_remaining_quantity(filled, left):
    stop = order(
        "PARTIALLY_FILLED",
        filled=filled,
        type="STOP_MARKET",
        origQty="0.04",
        stopPrice="90",
        side="SELL",
        reduceOnly=True,
    )
    reader = BinanceAccountReader(Venue(openOrders=[stop], openAlgoOrders=[]))
    (observed,) = reader.account(["BTCUSDT"]).value.open_orders
    if left is None:
        assert observed.stop is None
    else:
        assert observed.stop.remaining == left
