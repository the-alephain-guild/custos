"""Scripted USD-M market for the real local Binance adapter. No external traffic."""

from __future__ import annotations

import asyncio
import json
import time
from decimal import Decimal

from tests.fixtures.binance_futures_loopback import BinanceFuturesLoopback

SYMBOL = "BTCUSDT"


class TradingLoopback(BinanceFuturesLoopback):
    def __init__(self):
        super().__init__(leverage=20)
        self.subscriptions = {}
        self.private = None
        self.price = Decimal("0")
        self.orders = []
        self.entry = None
        self.trade = None
        self.exit_trade = None
        self.protection = None
        self.wallet = Decimal("1000")
        self.first_ms = (time.time_ns() // 60_000_000_000 - 14) * 60_000

    def _connected(self, private, writer):
        if private:
            self.private = writer

    def _subscription(self, request, writer):
        for topic in request.get("params", []):
            if request["method"] == "SUBSCRIBE":
                self.subscriptions[topic] = writer
                if self.trade and "@markPrice" in topic:
                    self._loop.create_task(self._mark())
            elif request["method"] == "UNSUBSCRIBE":
                if self.subscriptions.get(topic) is writer:
                    self.subscriptions.pop(topic, None)

    @staticmethod
    def _send(writer, message):
        content = json.dumps(message, separators=(",", ":")).encode("ascii")
        size = len(content)
        length = bytes([size]) if size < 126 else b"\x7e" + size.to_bytes(2, "big")
        writer.write(b"\x81" + length + content)

    async def feed(self, n):
        future = asyncio.run_coroutine_threadsafe(self._bar(n), self._loop)
        await asyncio.wait_for(asyncio.wrap_future(future), 5)

    async def mark(self):
        future = asyncio.run_coroutine_threadsafe(self._mark(), self._loop)
        await asyncio.wait_for(asyncio.wrap_future(future), 5)

    async def _mark(self):
        (writer,) = [w for topic, w in self.subscriptions.items() if "@markPrice" in topic]
        now = time.time_ns() // 1_000_000
        price = str(self.price)
        self._send(
            writer,
            dict(
                e="markPriceUpdate",
                E=now,
                s=SYMBOL,
                p=price,
                i=price,
                P=price,
                r="0",
                T=now + 3600000,
                st=1,
            ),
        )
        await writer.drain()

    async def _bar(self, n):
        start = self.first_ms + n * 60_000
        end = start + 59_999
        middle = 60000 + n * 10
        self.price = Decimal(middle + 2)
        for topic, writer in sorted(
            self.subscriptions.items(), key=lambda item: "kline" in item[0]
        ):
            channel = topic.split("@")[1]
            price = str(self.price)
            if channel == "kline_1m":
                msg = dict(
                    e="kline",
                    E=end,
                    s=SYMBOL,
                    k={
                        "t": start,
                        "T": end,
                        "s": SYMBOL,
                        "i": "1m",
                        "f": 4 * n + 1,
                        "L": 4 * n + 4,
                        "n": 4,
                        "o": str(middle),
                        "h": str(middle + 8),
                        "l": str(middle - 8),
                        "c": price,
                        "v": "4",
                        "q": str(middle * 4 + 2),
                        "V": "2",
                        "Q": str(middle * 2 + 8),
                        "x": True,
                        "B": "0",
                    },
                )
            elif channel == "markPrice":
                msg = dict(
                    e="markPriceUpdate",
                    E=end - 2,
                    s=SYMBOL,
                    p=price,
                    i=price,
                    P=price,
                    r="0",
                    T=end + 3600000,
                    st=1,
                )
            elif channel == "trade":
                msg = dict(
                    e="trade", E=end - 1, s=SYMBOL, t=4 * n + 4, p=price, q="1", T=end - 1, m=False
                )
            elif channel == "aggTrade":
                msg = dict(
                    e="aggTrade",
                    E=end - 1,
                    s=SYMBOL,
                    a=n + 1,
                    f=4 * n + 4,
                    l=4 * n + 4,
                    p=price,
                    q="1",
                    T=end - 1,
                    m=False,
                    st=1,
                )
            else:
                continue
            self._send(writer, msg)
        for writer in set(self.subscriptions.values()):
            await writer.drain()

    def _read(self, path, params):
        """Serve the account which actually filled the order, also after disconnect."""
        from tests.fixtures.binance_futures_loopback import _account

        symbol = "BTCUSDT"
        if path.endswith("/accountConfig"):
            return 200, {"multiAssetsMargin": False, "dualSidePosition": False}
        if path.endswith("/symbolConfig"):
            return 200, [
                dict(
                    symbol=symbol,
                    marginType="ISOLATED",
                    isAutoAddMargin=False,
                    leverage=self.leverage,
                    maxNotionalValue="1000000",
                )
            ]
        if path.endswith("/account"):
            row = _account()
            for values in (row, row["assets"][0]):
                for key, amount in values.items():
                    if amount == "1000":
                        values[key] = str(self.wallet)
            if self.trade and not self.exit_trade:
                row["positions"] = [
                    dict(
                        symbol=symbol,
                        positionSide="BOTH",
                        positionAmt=self.trade["qty"],
                        entryPrice=self.trade["price"],
                        unrealizedProfit="0",
                        leverage=str(self.leverage),
                        notional=self.trade["quoteQty"],
                        isolated=True,
                        isolatedWallet="0",
                        initialMargin="0",
                        maintMargin="0",
                        positionInitialMargin="0",
                        openOrderInitialMargin="0",
                        updateTime=self.trade["time"],
                    )
                ]
            return 200, row
        if path.endswith("/positionRisk") and self.trade and not self.exit_trade:
            return 200, [
                dict(
                    symbol=symbol,
                    positionSide="BOTH",
                    positionAmt=self.trade["qty"],
                    entryPrice=self.trade["price"],
                    markPrice=str(self.price),
                    unRealizedProfit="0",
                    leverage=str(self.leverage),
                    maxNotionalValue="1000000",
                    marginType="isolated",
                    isolatedMargin="0",
                    isolatedWallet="0",
                    liquidationPrice="0",
                    isAutoAddMargin="false",
                    notional=self.trade["quoteQty"],
                    updateTime=self.trade["time"],
                    breakEvenPrice=self.trade["price"],
                )
            ]
        if path.endswith("/openAlgoOrders"):
            return 200, [self.protection] if self.protection else []
        if (
            path.endswith("/algoOrder")
            and self.protection
            and params.get("clientAlgoId") == self.protection["clientAlgoId"]
        ):
            return 200, self.protection
        if (
            path.endswith("/order")
            and self.entry
            and params.get("origClientOrderId") == self.entry["clientOrderId"]
        ):
            return 200, self.entry
        if path in ("/fapi/v1/income", "/fapi/v1/userTrades"):
            trades = [
                trade
                for trade in (self.trade, self.exit_trade)
                if trade
                and int(params.get("startTime", 0)) <= trade["time"]
                and trade["time"] <= int(params.get("endTime", trade["time"]))
            ]
            if path.endswith("/userTrades"):
                order_id = params.get("orderId")
                return 200, [t for t in trades if order_id is None or str(t["orderId"]) == order_id]
            return 200, [
                dict(
                    symbol=SYMBOL,
                    incomeType="COMMISSION",
                    asset=t["commissionAsset"],
                    income=format(-Decimal(t["commission"]), "f"),
                    time=t["time"],
                    tranId=t["id"],
                    tradeId=str(t["id"]),
                )
                for t in trades
            ]
        return super()._answer("GET", path, params)

    def _answer(self, method, path, asked):
        if method == "GET":
            return self._read(path, asked)
        if method != "POST" or path not in {"/fapi/v1/order", "/fapi/v1/algoOrder"}:
            return super()._answer(method, path, asked)
        order = {
            k: v
            for k, v in asked.items()
            if k
            in (
                "side",
                "quantity",
                "newClientOrderId",
                "clientAlgoId",
                "type",
                "symbol",
                "stopPrice",
                "triggerPrice",
                "reduceOnly",
                "timeInForce",
                "workingType",
            )
        }
        self.orders.append(order)
        now = time.time_ns() // 1_000_000
        if self.private is None or len(self.orders) > 2 or asked["symbol"] != SYMBOL:
            return 400, {"code": -2019, "msg": "Unexpected simulated order"}
        if path.endswith("algoOrder"):
            return self._stop(order, now)
        if order["side"] != "BUY" or order["type"] != "MARKET" or len(self.orders) != 1:
            return 400, {"code": -2019, "msg": "Unexpected simulated entry"}
        client = order["newClientOrderId"]
        qty = order["quantity"]
        self.entry = dict(
            orderId=551,
            symbol=SYMBOL,
            status="NEW",
            clientOrderId=client,
            price="0",
            avgPrice="0",
            origQty=qty,
            executedQty="0",
            cumQuote="0",
            timeInForce="GTC",
            type="MARKET",
            reduceOnly=False,
            closePosition=False,
            side="BUY",
            positionSide="BOTH",
            stopPrice="0",
            workingType="CONTRACT_PRICE",
            priceProtect=False,
            origType="MARKET",
            priceMatch="NONE",
            selfTradePreventionMode="NONE",
            goodTillDate=0,
            time=now,
            updateTime=now,
        )

        self._loop.call_later(0.03, self._market_update, self.entry, 901, False)
        self._loop.call_later(0.09, self._market_update, self.entry, 901, True)
        return 200, self.entry

    def _market_update(self, order, trade_id, filled):
        """Fill at the current price. The protected exit scenario uses a flat price path."""
        qty = order["origQty"]
        closing = order["reduceOnly"]
        if closing:
            assert self.trade and not self.exit_trade and self.trade["qty"] == qty
            assert self.price == Decimal(self.trade["price"])
        when = time.time_ns() // 1_000_000
        amount = qty if filled else "0"
        price = str(self.price) if filled else "0"
        fee = format(Decimal(amount) * Decimal(price) * Decimal("0.0004"), "f")
        event = dict(
            s=SYMBOL,
            c=order["clientOrderId"],
            S=order["side"],
            o="MARKET",
            f="GTC",
            q=qty,
            p="0",
            ap=price,
            sp="0",
            x="TRADE" if filled else "NEW",
            X="FILLED" if filled else "NEW",
            i=order["orderId"],
            l=amount,
            z=amount,
            L=price,
            N="USDT",
            n=fee,
            T=when,
            t=trade_id if filled else 0,
            b="0",
            a="0",
            m=False,
            R=closing,
            wt="CONTRACT_PRICE",
            ot="MARKET",
            ps="BOTH",
            cp=False,
            AP="0",
            cr="0",
            pP=False,
            si=0,
            ss=0,
            rp="0",
            V="NONE",
        )
        self._send(self.private, dict(e="ORDER_TRADE_UPDATE", T=when, E=when, o=event))
        if filled:
            self.wallet -= Decimal(fee)
            quote = str(Decimal(amount) * Decimal(price))
            order.update(
                status="FILLED", avgPrice=price, executedQty=amount, cumQuote=quote, updateTime=when
            )
            trade = dict(
                symbol=SYMBOL,
                id=trade_id,
                orderId=order["orderId"],
                price=price,
                qty=amount,
                quoteQty=quote,
                realizedPnl="0",
                side=order["side"],
                positionSide="BOTH",
                time=when,
                buyer=not closing,
                maker=False,
                commission=fee,
                commissionAsset="USDT",
                marginAsset="USDT",
            )
            if closing:
                self.exit_trade = trade
            else:
                self.trade = trade
            cash = str(self.wallet)
            account = {
                "m": "ORDER",
                "B": [dict(a="USDT", wb=cash, cw=cash, bc="0")],
                "P": [
                    dict(
                        s=SYMBOL,
                        pa="0" if closing else qty,
                        ep="0" if closing else price,
                        bep="0" if closing else price,
                        cr="0",
                        up="0",
                        mt="isolated",
                        iw="0",
                        ps="BOTH",
                    )
                ],
            }
            self._send(self.private, dict(e="ACCOUNT_UPDATE", T=when, E=when, a=account))

    def _stop(self, order, now, *, algo_id=552, ack_delay=0.02):
        if (
            order["side"] != "SELL"
            or order["type"] != "STOP_MARKET"
            or order.get("reduceOnly") != "true"
        ):
            return 400, {"code": -2022, "msg": "Expected a reduce-only stop"}
        client = order["clientAlgoId"]
        qty = order["quantity"]
        trigger = order["triggerPrice"]
        working = order.get("workingType", "CONTRACT_PRICE")
        event = dict(
            caid=client,
            aid=algo_id,
            at="CONDITIONAL",
            o="STOP_MARKET",
            s=SYMBOL,
            S="SELL",
            ps="BOTH",
            f="GTC",
            q=qty,
            X="NEW",
            ai="",
            ap="0",
            aq="0",
            act="0",
            tp=trigger,
            p="0",
            V="NONE",
            wt=working,
            pm="NONE",
            cp=False,
            pP=False,
            R=True,
            tt=0,
            gtd=0,
            rm="",
        )
        self.stop_event = event
        self._loop.call_later(
            ack_delay, self._send, self.private, dict(e="ALGO_UPDATE", T=now, E=now, o=event)
        )
        self.protection = dict(
            algoId=algo_id,
            clientAlgoId=client,
            algoType="CONDITIONAL",
            orderType="STOP_MARKET",
            symbol=SYMBOL,
            side="SELL",
            positionSide="BOTH",
            timeInForce="GTC",
            quantity=qty,
            algoStatus="NEW",
            actualOrderId="",
            actualPrice="0",
            actualQty="0",
            triggerPrice=trigger,
            price="0",
            workingType=working,
            priceMatch="NONE",
            closePosition=False,
            priceProtect=False,
            reduceOnly=True,
            createTime=now,
            updateTime=now,
            triggerTime=0,
            goodTillDate=0,
        )

        return 200, self.protection


async def signed_payloads(store, observed):
    rows = await store._outbox.pending()
    payloads = dict(observed or {})
    for row in rows:
        assert payloads.setdefault(row.batch_id, row.payload) == row.payload
    return list(payloads.values())


async def exercise_protected_entry(exchange, host, store, verified, observed=None):
    """Drive only market data. No direct order calls or cache injection."""
    from custos.engines.nautilus.binance_ledger import venue_client_order_id

    instance = verified.command.deployment_instance_id
    runtime = host._active_nodes[str(instance)]
    (strategy,) = runtime.strategies
    assert strategy.is_running() and not exchange.orders
    for n in range(14):
        await exchange.feed(n)
        await asyncio.sleep(0.04)
    async with asyncio.timeout(15):
        while True:
            orders = runtime.cache.orders()
            if len(orders) >= 2 and all(str(o.status) in {"ACCEPTED", "FILLED"} for o in orders):
                break
            await asyncio.sleep(0.05)
    assert len(orders) == 2 and strategy.supertrend.initialized
    (entry,) = [o for o in orders if str(o.order_type) == "MARKET"]
    (stop,) = runtime.cache.orders_open()
    assert str(entry.status) == "FILLED" and str(entry.side) == "BUY"
    assert str(stop.status) == "ACCEPTED" and str(stop.side) == "SELL"
    assert str(stop.order_type) == "STOP_MARKET" and stop.is_reduce_only
    assert Decimal(str(stop.trigger_price)) == Decimal("58929.3")
    assert entry.filled_qty.as_decimal() == stop.quantity.as_decimal() == Decimal("0.001")
    assert Decimal(str(entry.avg_px)) == exchange.price == Decimal("60132")
    assert len(exchange.orders) == 2
    for order, request, key in [
        (entry, exchange.orders[0], "newClientOrderId"),
        (stop, exchange.orders[1], "clientAlgoId"),
    ]:
        assert venue_client_order_id(str(order.client_order_id), futures=True) == request[key]
    books = await store.load_takeover_books(instance)
    (lot,) = books.lots
    assert lot.side == "buy" and lot.quantity == Decimal("0.001")
    assert lot.client_order_id == str(entry.client_order_id)
    assert host.engine_positions(str(instance)) == (
        (lot.position_id, lot.instrument_id, lot.quantity),
    )
    (working,) = [o for o in books.orders if not o.released]
    assert (
        working.protective
        and working.side == "sell"
        and working.client_order_id == str(stop.client_order_id)
    )
    batches = [json.loads(raw) for raw in await signed_payloads(store, observed)]
    fills = [b["facts"] for b in batches if any(f["kind"] == "execution_fill" for f in b["facts"])]
    ((execution, fill, fee),) = fills
    assert execution["venue_trade_id"] == "901" and execution["side"] == "buy"
    assert execution["quantity"] == "0.001" and execution["price"] == "60132"
    assert fill["fill_id"] == fee["fill_id"] and fee["currency"] == "USDT"
    assert Decimal(execution["fee"]) == Decimal(fee["amount"]) == Decimal("0.0240528")
    await exchange.mark()
    async with asyncio.timeout(5):
        while True:
            equity, positions = await host.runner_fact_risk_snapshot(str(instance), "USDT")
            if equity == exchange.wallet == Decimal("999.9759472"):
                break
            await asyncio.sleep(0.05)
    (position,) = positions
    assert (
        Decimal(position["quantity"]) == Decimal("0.001")
        and Decimal(position["mark_price"]) == exchange.price
    )
    print(
        "Native SuperTrend filled 0.001 BTC at 60132, fee 0.0240528 USDT, protected at 58929.3",
        flush=True,
    )
