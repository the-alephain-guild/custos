"""A real recovered node asks the loopback venue to close a protected position."""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
from decimal import Decimal
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from custos_toolkit.signals.types import Signal, SignalDirection
from custos_toolkit_nautilus.adapter.tick_monitor import TakeProfitLevelState, TickMonitorManager

from custos.core.platform_process_fence import PlatformProcessRegistry
from tests.fixtures.binance_trading_loopback import SYMBOL, TradingLoopback
from tests.integration.binance_node_restart import stage, start


class RefusingVenue(TradingLoopback):
    """The first rejection does not name reduce-only. Only the next two do."""

    def __init__(self):
        super().__init__()
        self.lost = None
        self.rejections = []

    async def _before_reply(self, method, path, status, answer):
        if (
            method == "POST"
            and path == "/fapi/v1/order"
            and status == 400
            and answer["code"] == -2019
        ):
            # Leave the original close in flight past the strategy's five-second timer.
            await asyncio.sleep(8)

    def lose_stop(self):
        """Withdraw the stop from the exchange side only, without a runner request."""
        assert self.rejections == [-2019, -2022, -2022]
        assert self.protection and self.protection["algoId"] == 552
        self.lost, self.protection = self.protection, None
        now = time.time_ns() // 1_000_000
        event = dict(self.stop_event, X="CANCELED")
        self._loop.call_soon_threadsafe(
            self._send, self.private, dict(e="ALGO_UPDATE", T=now, E=now, o=event)
        )

    def _read(self, path, params):
        if path.endswith("/algoOrder") and self.lost:
            if params.get("clientAlgoId") == self.lost["clientAlgoId"]:
                return 200, dict(self.lost, algoStatus="CANCELED")
        if path.endswith(("/order", "/algoOrder")):
            client = params.get("origClientOrderId") or params.get("clientAlgoId")
            if client and any(client == row.get("newClientOrderId") for row in self.orders[2:]):
                return 400, {"code": -2013, "msg": "Order does not exist."}
        return super()._read(path, params)

    def _answer(self, method, path, asked):
        if len(self.orders) < 2 or method == "GET":
            return super()._answer(method, path, asked)
        now = time.time_ns() // 1_000_000
        if method != "POST" or path not in ("/fapi/v1/order", "/fapi/v1/algoOrder"):
            return super()._answer(method, path, asked)
        request = {
            key: value
            for key, value in asked.items()
            if key
            in (
                "symbol",
                "side",
                "type",
                "quantity",
                "newClientOrderId",
                "clientAlgoId",
                "triggerPrice",
                "reduceOnly",
                "workingType",
            )
        }
        self.orders.append(request)
        if (
            request.get("side") != "SELL"
            or request.get("reduceOnly") != "true"
            or request.get("symbol") != SYMBOL
            or Decimal(request["quantity"]) != Decimal("0.001")
        ):
            return 400, {"code": -2019, "msg": "Unexpected order form"}
        if path.endswith("algoOrder"):
            if self.protection or len(self.orders) != 6:
                return 400, {"code": -2019, "msg": "Unexpected stop"}
            return self._stop(request, now, algo_id=553, ack_delay=0.5)
        assert request["type"] == "MARKET"
        code, reason = (
            (-2022, "ReduceOnly Order is rejected.")
            if self.rejections
            else (-2019, "Margin is insufficient.")
        )
        self.rejections.append(code)
        return 400, {"code": code, "msg": reason}


async def rejected_closes(host, store, verified, venue):
    identity = verified.command.deployment_instance_id
    instance = str(identity)
    runtime = host._active_nodes[instance]
    (strategy,) = runtime.strategies
    (position,) = runtime.cache.positions_open()
    ctx = strategy._contexts[position.instrument_id]
    tracker = ctx.order_tracker
    (original,) = runtime.cache.orders_open()
    # A mark price values the position but does not give the risk engine
    # a trade price. Its local denial must not count as a venue refusal.
    strategy.close_position(position, reduce_only=True)
    async with asyncio.timeout(5):
        while tracker.close_reject_count == 0:
            await asyncio.sleep(0.05)
    assert tracker.close_reject_count == 1 and not tracker.reduce_only_refused
    assert len(venue.orders) == 2 and runtime.cache.orders_open() == [original]
    assert any(str(order.status) == "DENIED" for order in runtime.cache.orders())
    print("No trade price: local denial left the original stop in force", flush=True)
    await venue.feed(13)
    # Exercise two equal shares of a one-lot position in this process only.
    # The first target is below the venue step. At the second, exactly one
    # lot may be sent, provided no competing close is still waiting.
    scaled = TickMonitorManager(
        mode="hybrid",
        tp_method="scaled",
        tp_levels=[
            {"target_pct": Decimal(pct), "exit_pct": Decimal("0.5")} for pct in ("0.02", "0.04")
        ],
    )
    scaled.init_position(Decimal("60132"), True, quantity=Decimal(str(position.quantity)))
    for number in range(1, 4):
        async with asyncio.timeout(6):
            while not tracker.can_submit_close(strategy.clock.timestamp_ns()):
                await asyncio.sleep(0.05)
        # Exercise the exit path before dispatch, not only the rejection
        # handler. The hybrid stop must still be resting when the close arrives.
        strategy._execution_coordinator._execute_trailing_stop_exit_for_pair(
            ctx, Decimal("60132"), "local protected tick exit"
        )
        if number == 1:
            async with asyncio.timeout(7):
                while len(venue.orders) < 3 or not tracker.can_submit_close(
                    strategy.clock.timestamp_ns()
                ):
                    await asyncio.sleep(0.05)
            assert tracker.close_reject_count == 1
            (inflight,) = runtime.cache.orders_inflight(instrument_id=ctx.instrument_id)
            assert inflight.is_reduce_only
            count = len(runtime.cache.orders())
            strategy._signal_execution_coordinator.execute_exit_for_pair(
                ctx,
                Signal(direction=SignalDirection.EXIT_LONG, price=Decimal("60132")),
                SimpleNamespace(close=Decimal("60132")),
            )
            previous = ctx.tick_monitor
            try:
                ctx.tick_monitor = scaled
                strategy._execution_coordinator._drain_exit_actions(ctx, Decimal("64000"))
                assert scaled.level_state(2) is TakeProfitLevelState.ARMED
                assert scaled.reserved_exit_quantity() == 0
            finally:
                ctx.tick_monitor = previous
            assert len(runtime.cache.orders()) == count
            assert len(venue.orders) == 3 and runtime.cache.orders_open() == [original]
            print(
                "Late answer: a bar exit sent no duplicate and retained the original stop",
                flush=True,
            )
        async with asyncio.timeout(6):
            while tracker.close_reject_count < number + 1:
                await asyncio.sleep(0.05)
        assert tracker.reduce_only_refused == (number > 1)
        assert runtime.cache.orders_open() == [original]
        assert original.client_order_id in tracker.exchange_sl_order_ids
        assert ctx.unprotected is None
        assert len(venue.orders) == 2 + number
        print("Original stop retained after rejection", number, flush=True)

    venue.ask("lose_stop")
    async with asyncio.timeout(5):
        while ctx.unprotected is None:
            await asyncio.sleep(0.02)
    print("Exchange withdrew stop independently, protection loss detected", flush=True)
    async with asyncio.timeout(17):
        while True:
            orders = runtime.cache.orders_open()
            if (
                len(orders) == 1
                and str(orders[0].venue_order_id) == "553"
                and ctx.unprotected is None
            ):
                break
            await asyncio.sleep(0.05)
    (stop,) = orders
    assert stop.is_reduce_only and str(stop.side) == "SELL"
    assert str(stop.status) == "ACCEPTED" and stop.quantity == position.quantity
    assert stop.trigger_price == original.trigger_price
    assert stop.client_order_id in tracker.exchange_sl_order_ids
    assert store.load_reduce_only_sync(identity).cause == "takeover"
    assert "reduce_only" in host.new_exposure_refusals(instance)
    books = await store.load_takeover_books(identity)
    (lot,) = books.lots
    assert lot.quantity == Decimal("0.001")
    (working,) = [order for order in books.orders if not order.released]
    assert working.protective and working.client_order_id == str(stop.client_order_id)
    print("Replacement stop accepted and recorded after independent cancellation", flush=True)
    await check_restored_protection(host, store, verified)
    previous = ctx.tick_monitor
    try:
        ctx.tick_monitor = scaled
        before = tracker.close_reject_count
        strategy._execution_coordinator._drain_exit_actions(ctx, Decimal("62000"))
        assert len(venue.orders) == 6 and scaled.reserved_exit_quantity() == 0
        if not tracker.can_submit_close(strategy.clock.timestamp_ns()):
            # Repair may finish before the previous rejection cooldown.
            # This tick must not spend the level or submit through the cooldown.
            strategy._execution_coordinator._drain_exit_actions(ctx, Decimal("64000"))
            assert scaled.level_state(2) is TakeProfitLevelState.ARMED
            assert len(venue.orders) == 6 and scaled.reserved_exit_quantity() == 0
        async with asyncio.timeout(6):
            while not tracker.can_submit_close(strategy.clock.timestamp_ns()):
                await asyncio.sleep(0.05)
        strategy._execution_coordinator._drain_exit_actions(ctx, Decimal("64000"))
        async with asyncio.timeout(6):
            while len(venue.orders) < 7 or scaled.level_state(2) is TakeProfitLevelState.PENDING:
                await asyncio.sleep(0.02)
        assert scaled.level_state(2) is TakeProfitLevelState.ARMED
        assert scaled.reserved_exit_quantity() == 0
        assert tracker.close_reject_count == before
        assert runtime.cache.orders_open() == [stop] and ctx.unprotected is None
        print(
            "Scaled exit waited for the earlier close, sent one lot and kept the repaired stop",
            flush=True,
        )
    finally:
        ctx.tick_monitor = previous


async def check_restored_protection(host, store, verified) -> None:
    from custos.cli._daemon import _position_takeover
    from tests.test_nt_trading_node_host import _credential

    takeover = _position_takeover(
        "nautilus",
        state_store=store,
        capability=host._capability_receipt,
        fact_emitter=host._runner_fact_emitter,
        venue_proxy=None,
        host=host,
    )
    differences = await takeover.differences(
        verified=verified,
        runtime_spec=verified.command.to_runtime_spec().model_dump(mode="python"),
        credential=_credential(),
    )
    assert not differences, differences
    assert store.load_reduce_only_sync(verified.command.deployment_instance_id).cause == "takeover"
    print("Fresh venue and local books agree on the replacement, restriction retained", flush=True)


def main() -> None:
    root = Path(os.environ["CUSTOS_LOCAL_CANDIDATE"]).resolve(strict=True)
    with tempfile.TemporaryDirectory() as tmp, RefusingVenue() as market:
        home = Path(tmp).resolve()
        registry = PlatformProcessRegistry.initialize(home / "authority", host_scope_id=uuid4())
        binding = registry.binding
        registry.close()
        stage(home, binding, market, False, start, root)
        original = market.protection.copy()
        run = partial(start, after_recovery=rejected_closes)
        stage(home, binding, market, True, run, root, expected_orders=7)
        assert market.rejections == [-2019, -2022, -2022, -2022]
        assert not any(
            method == "DELETE" and "order" in path.lower() for method, path in market.requests
        )
        assert market.lost == original
        assert market.protection["algoId"] == 553
        assert market.protection["triggerPrice"] == original["triggerPrice"]
        assert market.wallet == Decimal("999.9759472")
        assert len({row["newClientOrderId"] for row in market.orders[2:5]}) == 3
        print(
            "Three refused closes and a refused scaled exit, one stop repaired, no new fill",
            flush=True,
        )


if __name__ == "__main__":
    main()
