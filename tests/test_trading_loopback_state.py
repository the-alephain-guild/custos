"""What a fresh reader sees after the first runner has disconnected."""

import asyncio
import io
from decimal import Decimal

from custos.engines.nautilus.binance_account_reader import BinanceAccountReader
from tests.engines.nautilus.test_binance_account_reader import stamped
from tests.fixtures.binance_trading_loopback import SYMBOL, TradingLoopback


class Reads:
    trading_mode = "live"

    def __init__(self, venue):
        self.venue = venue

    def get(self, path, parameters, *, signed=True):
        status, body = self.venue._answer("GET", path, {k: str(v) for k, v in parameters.items()})
        assert status == 200
        return stamped(1, body)


def test_fresh_reader_sees_one_held_lot_its_fee_and_its_original_stop():
    venue = TradingLoopback()
    try:
        venue.private = io.BytesIO()
        venue.price = Decimal("60132")
        venue.leverage = 3
        reader = BinanceAccountReader(Reads(venue))
        assert reader.account([SYMBOL]).value.net(SYMBOL) == 0
        status, _ = venue._answer(
            "POST",
            "/fapi/v1/order",
            dict(
                symbol=SYMBOL, side="BUY", type="MARKET", quantity="0.001", newClientOrderId="entry"
            ),
        )
        assert status == 200
        venue._loop.run_until_complete(asyncio.sleep(0.11))
        status, _ = venue._answer(
            "POST",
            "/fapi/v1/algoOrder",
            dict(
                symbol=SYMBOL,
                side="SELL",
                type="STOP_MARKET",
                quantity="0.001",
                clientAlgoId="stop",
                triggerPrice="58929.3",
                reduceOnly="true",
            ),
        )
        assert status == 200
        venue._loop.run_until_complete(asyncio.sleep(0.04))
        venue.private = None
        reopened = BinanceAccountReader(Reads(venue))
        held = reopened.account([SYMBOL]).value
        assert held.net(SYMBOL) == Decimal("0.001")
        assert dict(held.assets)["USDT"] == Decimal("999.9759472")
        assert [row.venue_id for row in held.open_orders] == ["stop"]
        entry = reopened.order_outcome(SYMBOL, "entry").value
        assert entry.standing == "over" and entry.filled == Decimal("0.001")
        (trade,) = entry.trades
        assert trade.trade_id == "901" and trade.fill.fee == Decimal("0.0240528")
        assert reopened.conditional_order_outcome(SYMBOL, "stop").value.standing == "resting"
    finally:
        venue._loop.close()
