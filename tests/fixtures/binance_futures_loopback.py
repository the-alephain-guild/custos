"""Binance USD-M futures on the loopback address, for the engine's own client.

It answers what the client asks between connecting and the first order, and keeps every
request in the order it came. It runs on a thread of its own: the leverage check blocks the
event loop of the node, and has to be answered meanwhile.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlsplit

_SYMBOL = "BTCUSDT"
_EXCHANGE_INFO = {
    "timezone": "UTC",
    "serverTime": 1,
    "rateLimits": [],
    "exchangeFilters": [],
    "assets": [{"asset": "USDT", "marginAvailable": True, "autoAssetExchange": "0"}],
    "symbols": [
        {
            "symbol": _SYMBOL,
            "pair": _SYMBOL,
            "contractType": "PERPETUAL",
            "deliveryDate": 4133404800000,
            "onboardDate": 1569398400000,
            "status": "TRADING",
            "maintMarginPercent": "2.5",
            "requiredMarginPercent": "5",
            "baseAsset": "BTC",
            "quoteAsset": "USDT",
            "marginAsset": "USDT",
            "pricePrecision": 2,
            "quantityPrecision": 3,
            "baseAssetPrecision": 8,
            "quotePrecision": 8,
            "underlyingType": "COIN",
            "underlyingSubType": [],
            "triggerProtect": "0.05",
            "liquidationFee": "0.01",
            "marketTakeBound": "0.05",
            "maxMoveOrderLimit": 10000,
            "filters": [
                {
                    "filterType": "PRICE_FILTER",
                    "minPrice": "0.1",
                    "maxPrice": "1000000",
                    "tickSize": "0.1",
                },
                {
                    "filterType": "LOT_SIZE",
                    "minQty": "0.001",
                    "maxQty": "1000",
                    "stepSize": "0.001",
                },
                {
                    "filterType": "MARKET_LOT_SIZE",
                    "minQty": "0.001",
                    "maxQty": "100",
                    "stepSize": "0.001",
                },
                {"filterType": "MIN_NOTIONAL", "notional": "5"},
            ],
            "orderTypes": ["LIMIT", "MARKET", "STOP", "STOP_MARKET"],
            "timeInForce": ["GTC", "IOC", "FOK", "GTX"],
        }
    ],
}


def _account() -> dict[str, Any]:
    balances = {
        "walletBalance": "1000",
        "unrealizedProfit": "0",
        "marginBalance": "1000",
        "maintMargin": "0",
        "initialMargin": "0",
        "positionInitialMargin": "0",
        "openOrderInitialMargin": "0",
        "crossWalletBalance": "1000",
        "crossUnPnl": "0",
        "availableBalance": "1000",
        "maxWithdrawAmount": "1000",
    }
    return {
        "feeTier": 0,
        "canTrade": True,
        "canDeposit": True,
        "canWithdraw": True,
        "updateTime": 0,
        "multiAssetsMargin": False,
        "totalInitialMargin": "0",
        "totalMaintMargin": "0",
        "totalWalletBalance": "1000",
        "totalUnrealizedProfit": "0",
        "totalMarginBalance": "1000",
        "totalPositionInitialMargin": "0",
        "totalOpenOrderInitialMargin": "0",
        "totalCrossWalletBalance": "1000",
        "totalCrossUnPnl": "0",
        "availableBalance": "1000",
        "maxWithdrawAmount": "1000",
        "assets": [{"asset": "USDT", "marginAvailable": True, "updateTime": 1, **balances}],
        "positions": [],
    }


class BinanceFuturesLoopback:
    """``leverage`` is what the account stands at. ``refuse_leverage`` keeps it there."""

    def __init__(self, *, leverage: int, refuse_leverage: bool = False) -> None:
        self.leverage = leverage
        self.refuse_leverage = refuse_leverage
        # What the settings read answers instead, from the first request on.
        self.settings: Callable[[], tuple[int, Any]] | None = None
        self.requests: list[tuple[str, str]] = []
        self._started = threading.Event()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def bind(self, monkeypatch, *, mode: str):
        """Keep account, market, execution and leverage requests on this listener."""
        import http.client

        from nautilus_trader.adapters.binance import (
            BinanceDataClientConfig,
            BinanceExecutionClientConfig,
        )

        from custos.engines.nautilus import binance_rest, venue_binance

        http_url = f"http://127.0.0.1:{self.port}"
        ws_url = f"ws://127.0.0.1:{self.port}/ws"
        keys = {"api_key": "test-key", "api_secret": "test-secret"}
        build_data = venue_binance.build_data_client_config_for_mode
        assert mode in ("live", "testnet")
        entry = "build_exec_client_config_" + mode
        build_exec = getattr(venue_binance, entry)

        def data(spec, credential, mode, *, proxy=None):
            made = build_data(spec, credential, mode, proxy=proxy)
            return BinanceDataClientConfig(
                product_type=made.product_type,
                environment=made.environment,
                base_url_http=http_url,
                base_url_ws=ws_url,
                instrument_provider=made.instrument_provider,
                **keys,
            )

        def execution(spec, credential, *, proxy=None):
            made = build_exec(spec, credential, proxy=proxy)
            return BinanceExecutionClientConfig(
                account_id=made.account_id,
                product_type=made.product_type,
                environment=made.environment,
                base_url_http=http_url,
                base_url_ws=ws_url,
                oms_type=made.oms_type,
                futures_leverages=made.futures_leverages,
                use_ws_trading=made.use_ws_trading,
                instrument_provider=made.instrument_provider,
                **keys,
            )

        monkeypatch.setattr(venue_binance, "build_data_client_config_for_mode", data)
        monkeypatch.setattr(venue_binance, entry, execution)
        monkeypatch.setattr(
            binance_rest,
            "_connect_to",
            lambda _proxy: (
                lambda _host, timeout: http.client.HTTPConnection(
                    "127.0.0.1", self.port, timeout=timeout
                )
            ),
        )

    def __enter__(self) -> BinanceFuturesLoopback:
        self._thread.start()
        assert self._started.wait(5)
        return self

    def __exit__(self, *_error: object) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)
        assert not self._thread.is_alive()

    def asked(self, method: str, path: str) -> int:
        return self.requests.count((method, path))

    def _serve(self) -> None:
        asyncio.set_event_loop(self._loop)
        server = self._loop.run_until_complete(
            asyncio.start_server(self._connection, "127.0.0.1", 0)
        )
        self.port = server.sockets[0].getsockname()[1]
        self._started.set()
        self._loop.run_forever()
        server.close()
        for task in asyncio.all_tasks(self._loop):
            task.cancel()
        self._loop.run_until_complete(asyncio.sleep(0.05))
        self._loop.close()

    async def _connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode("ascii").split("\r\n")
                method, target, _version = head[0].split(" ")
                headers = {
                    name.lower(): value.strip()
                    for name, value in (line.split(":", 1) for line in head[1:] if line)
                }
                body = await reader.readexactly(int(headers.get("content-length", "0")))
                url = urlsplit(target)
                if headers.get("upgrade", "").lower() == "websocket":
                    self._connected("listenKey" in parse_qs(url.query), writer)
                    await self._stream(reader, writer, headers["sec-websocket-key"])
                    return
                self.requests.append((method, url.path))
                asked = {k: v[0] for k, v in parse_qs(f"{url.query}&{body.decode()}").items()}
                status, answer = self._answer(method, url.path, asked)
                await self._before_reply(method, url.path, status, answer)
                content = json.dumps(answer).encode()
                writer.write(
                    f"HTTP/1.1 {status} Answer\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(content)}\r\n\r\n".encode()
                    + content
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    async def _before_reply(self, method: str, path: str, status: int, answer: Any) -> None:
        """Let one test delay a reply without stalling other requests or the feed."""

    def _connected(self, private: bool, writer: asyncio.StreamWriter) -> None:
        pass

    def _subscription(self, request: dict[str, Any], writer: asyncio.StreamWriter) -> None:
        pass

    async def _stream(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, key: str
    ) -> None:
        accept = base64.b64encode(
            hashlib.sha1(
                f"{key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11".encode(), usedforsecurity=False
            ).digest()
        ).decode()
        writer.write(
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n".encode()
        )
        while True:
            first, second = await reader.readexactly(2)
            size = second & 0x7F
            if size == 126:
                size = int.from_bytes(await reader.readexactly(2), "big")
            mask = await reader.readexactly(4)
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(await reader.readexactly(size)))
            if first & 0x0F == 8:
                return
            if first & 0x0F == 9:
                writer.write(bytes([0x8A, len(data)]) + data)
            elif first & 0x0F == 1:
                request = json.loads(data)
                self._subscription(request, writer)
                reply = json.dumps({"result": None, "id": request.get("id")}).encode()
                writer.write(bytes([0x81, len(reply)]) + reply)
            await writer.drain()

    def _answer(self, method: str, path: str, asked: dict[str, str]) -> tuple[int, Any]:
        name = path.rpartition("/")[2]
        if name == "leverage":
            if self.refuse_leverage:
                return 400, {"code": -4028, "msg": "Leverage is not valid"}
            self.leverage = int(asked["leverage"])
            return 200, {
                "symbol": asked["symbol"],
                "leverage": self.leverage,
                "maxNotionalValue": "1000000",
            }
        if name == "symbolConfig":
            if self.settings is not None:
                return self.settings()
            return 200, [
                {
                    "symbol": asked["symbol"],
                    "marginType": "CROSSED",
                    "isAutoAddMargin": False,
                    "leverage": self.leverage,
                    "maxNotionalValue": "1000000",
                }
            ]
        if name == "order" and method == "POST":
            return 400, {"code": -2019, "msg": "Margin is insufficient."}
        return 200, {
            "time": {"serverTime": int(time.time() * 1000)},
            "ping": {},
            "exchangeInfo": _EXCHANGE_INFO,
            "listenKey": {"listenKey": "k" * 64},
            "account": _account(),
            "dual": {"dualSidePosition": False},
        }.get(name, [])
