"""Recover a protected position after a crash and drive a real strategy exit on loopback."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from decimal import Decimal
from functools import partial
from pathlib import Path
from uuid import uuid4

from custos.core.platform_process_fence import PlatformProcessRegistry
from tests.fixtures.binance_trading_loopback import SYMBOL, TradingLoopback, signed_payloads
from tests.integration.binance_node_restart import stage, start


class ClosingVenue(TradingLoopback):
    """The venue leaves stops resting until the strategy explicitly cancels them."""

    def __init__(self):
        super().__init__()
        self.close_order = None
        self.cancelled = None
        self.premature_cancel = False

    def _read(self, path, params):
        if path.endswith("/order") and self.close_order:
            if params.get("origClientOrderId") == self.close_order["clientOrderId"]:
                return 200, self.close_order
        if path.endswith("/algoOrder") and self.cancelled:
            if params.get("clientAlgoId") == self.cancelled["clientAlgoId"]:
                return 200, self.cancelled
        return super()._read(path, params)

    def _answer(self, method, path, asked):
        if method == "DELETE" and "order" in path.lower():
            if not self.exit_trade:
                self.premature_cancel = True
            return self._cancel_stop(path, asked)
        if method != "POST" or path != "/fapi/v1/order" or len(self.orders) < 2:
            return super()._answer(method, path, asked)
        fields = ("symbol", "side", "type", "quantity", "newClientOrderId", "reduceOnly")
        order = {key: asked.get(key) for key in fields}
        self.orders.append(order)
        if (
            not self.protection
            or self.close_order
            or order["symbol"] != SYMBOL
            or order["side"] != "SELL"
            or order["type"] != "MARKET"
            or order["reduceOnly"] != "true"
            or order["quantity"] != self.trade["qty"]
            or not order["newClientOrderId"]
        ):
            return 400, {"code": -2022, "msg": "Expected one protected reduce-only exit"}
        now = time.time_ns() // 1_000_000
        self.close_order = dict(
            self.entry,
            orderId=553,
            clientOrderId=order["newClientOrderId"],
            status="NEW",
            side="SELL",
            reduceOnly=True,
            avgPrice="0",
            executedQty="0",
            cumQuote="0",
            time=now,
            updateTime=now,
        )
        self._loop.call_later(0.03, self._market_update, self.close_order, 902, False)
        self._loop.call_later(0.8, self._market_update, self.close_order, 902, True)
        return 200, self.close_order

    def _cancel_stop(self, path, asked):
        if (
            path != "/fapi/v1/algoOrder"
            or not self.protection
            or not (
                asked.get("clientAlgoId") == self.protection["clientAlgoId"]
                or asked.get("algoId") == str(self.protection["algoId"])
            )
        ):
            return 400, {"code": -2011, "msg": "Unknown stop"}
        now = time.time_ns() // 1_000_000
        self.cancelled = dict(self.protection, algoStatus="CANCELED", updateTime=now)
        self.protection = None
        event = dict(self.stop_event, X="CANCELED")
        self._loop.call_later(
            0.03, self._send, self.private, dict(e="ALGO_UPDATE", T=now, E=now, o=event)
        )
        return 200, {"algoId": 552, "clientAlgoId": event["caid"], "code": "200", "msg": "success"}


async def protected_exit(host, store, verified, venue):
    from nautilus_trader.model import PriceType

    identity = verified.command.deployment_instance_id
    instance = str(identity)
    runtime = host._active_nodes[instance]
    (strategy,) = runtime.strategies
    (stop,) = runtime.cache.orders_open()
    ctx = strategy._contexts[stop.instrument_id]
    await venue.feed(13)
    async with asyncio.timeout(5):
        while runtime.cache.price(stop.instrument_id, PriceType.LAST) is None:
            await asyncio.sleep(0.02)
    strategy._execution_coordinator._execute_trailing_stop_exit_for_pair(
        ctx, Decimal("60132"), "protected exit after restart"
    )
    async with asyncio.timeout(6):
        while len(venue.orders) < 3:
            await asyncio.sleep(0.02)
    assert str(runtime.cache.order(stop.client_order_id).status) == "ACCEPTED"
    assert runtime.cache.positions_open()
    print("Reduce-only exit submitted with the original stop still working", flush=True)
    async with asyncio.timeout(10):
        while (
            runtime.cache.positions_open()
            or runtime.cache.orders_open()
            or str(runtime.cache.order(stop.client_order_id).status) != "CANCELED"
        ):
            await asyncio.sleep(0.05)
    assert not ctx.order_tracker.exchange_sl_order_ids
    await verify_flat(host, store, verified, venue)


async def verify_flat(host, store, verified, venue):
    identity = verified.command.deployment_instance_id
    instance = str(identity)
    assert not host.engine_positions(instance)
    assert not host._active_nodes[instance].cache.orders_open()
    assert "reduce_only" in host.new_exposure_refusals(instance)
    books = await store.load_takeover_books(identity)
    assert not books.lots and len(books.booked) == 2, books
    assert len(books.orders) == 3 and all(order.released for order in books.orders), books
    batches = [json.loads(raw)["facts"] for raw in await signed_payloads(store, None)]
    (closed,) = [f for facts in batches for f in facts if f["kind"] == "position_closed"]
    print("Signed closed position", closed["realized_pnl"], closed["currency"], flush=True)
    assert closed["currency"] == "USDT"
    assert Decimal(closed["realized_pnl"]) == venue.wallet - Decimal("1000")
    executions = [facts for facts in batches if any(f["kind"] == "execution_fill" for f in facts)]
    assert len(executions) == 2
    by_trade = {
        execution["venue_trade_id"]: (execution, fill, fee) for execution, fill, fee in executions
    }
    assert set(by_trade) == {"901", "902"}
    assert closed["opened_at"] == by_trade["901"][0]["occurred_at"]
    assert closed["closed_at"] == by_trade["902"][0]["occurred_at"]
    for trade_id, side in (("901", "buy"), ("902", "sell")):
        execution, fill, fee = by_trade[trade_id]
        assert execution["side"] == side and execution["quantity"] == "0.001"
        assert fill["fill_id"] == fee["fill_id"] and fee["currency"] == "USDT"
        assert Decimal(execution["fee"]) == Decimal(fee["amount"]) == Decimal("0.0240528")
    equity, positions = await host.runner_fact_risk_snapshot(instance, "USDT")
    assert not positions and equity == venue.wallet == Decimal("999.9518944"), (positions, equity)
    print(
        "Flat, no working orders, two signed fills, two commissions, equity 999.9518944", flush=True
    )


def main() -> None:
    root = Path(os.environ["CUSTOS_LOCAL_CANDIDATE"]).resolve(strict=True)
    with tempfile.TemporaryDirectory() as tmp, ClosingVenue() as market:
        home = Path(tmp).resolve()
        registry = PlatformProcessRegistry.initialize(home / "authority", host_scope_id=uuid4())
        binding = registry.binding
        registry.close()
        stage(home, binding, market, False, start, root)
        original = market.protection.copy()
        run = partial(start, after_recovery=protected_exit, expected_fills=2)
        stage(home, binding, market, True, run, root, expected_orders=3)
        run = partial(start, verify_restart=verify_flat, expected_fills=2)
        stage(home, binding, market, True, run, root, expected_orders=3)
        assert not market.premature_cancel and market.protection is None
        assert market.cancelled["clientAlgoId"] == original["clientAlgoId"]
        assert market.exit_trade["qty"] == market.trade["qty"] == "0.001"
        assert market.wallet == Decimal("999.9518944")
        print(
            "Venue confirmed one close and cancellation of the original stop after fill", flush=True
        )


if __name__ == "__main__":
    main()
