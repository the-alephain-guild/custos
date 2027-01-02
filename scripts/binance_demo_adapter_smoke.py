"""Send one small round of orders to Binance Demo Trading through the runner's own
Binance clients, and record every host they connect to.

The round is one order rested and cancelled, then a market entry and its reduce-only
close, on one USD-M perpetual. It shows that the clients the ``testnet`` mode builds
reach Demo and trade there. It is not evidence that a strategy, a runner or the
production exchange works.

Every connection to the venue goes through a proxy this script opens on the loopback
address. The proxy knows the two Demo futures hosts and refuses every other name, so
a client that tried another exchange, the production one included, could not reach
it: the attempt is recorded and the run fails.

Without ``--send`` the script prints what it would do and opens no connection. With
``--send`` and ``--i-understand-this-sends-orders`` it trades, with virtual funds.

Usage::

    uv run --offline --extra nautilus python -I scripts/binance_demo_adapter_smoke.py

    env -u all_proxy SOPS_AGE_KEY_FILE=<age key file> \\
      uv run --offline --extra nautilus python -I scripts/binance_demo_adapter_smoke.py \\
      --send --i-understand-this-sends-orders \\
      --key-id <vault key id> --tenant-id <tenant id> --result-file <new file>

``--read-account`` (with ``--key-id`` and ``--tenant-id``) sends no order: it makes two
signed reads, one on the Demo futures host and one on the Demo spot host, and prints
whether the key can read the account number and which modes the account is in. The
number itself is not printed.

The credential comes from the runner's vault. ``CUSTOS_VENUE_PROXY_URL`` is honoured:
the script's own proxy then reaches Demo through that one. The result file holds one
JSON line for each step and each host, and never the key or the secret.

The account must be in one-way mode and hold no position and no resting order on the
symbol; the run is refused otherwise. However it ends, every order on the symbol is
then cancelled and its position closed, the way ``scripts/binance_demo_stop_probe.py``
clears one, so nothing else may trade the same symbol on the account meanwhile. Demo
now and then refuses a reduce-only close; the position is then left for the operator,
and the outcome says that the account is not flat.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import importlib.util
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from decimal import Decimal
from pathlib import Path
from queue import SimpleQueue
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote, urlsplit

if TYPE_CHECKING:
    from custos.core.venue_proxy import VenueProxy

DEMO_FUTURES_HOSTS = frozenset({"demo-fapi.binance.com", "demo-fstream.binance.com"})
DEMO_SPOT_HOST = "demo-api.binance.com"
_HEADER_LIMIT = 16 * 1024
_CONNECT_TIMEOUT_SECS = 20.0

# How far below the price the order that must not fill rests.
_REST_BELOW = Decimal("0.05")
_POLL_SECS = 0.1

STEPS = ("rested", "queried", "cancelled", "entered", "closed")


class SmokeRefused(RuntimeError):
    """The run may not start, or may not go on; nothing more is sent."""


class Record:
    """The result file: one JSON line per event, created new and never overwritten."""

    def __init__(self, path: Path | None) -> None:
        self._file = None
        if path is not None:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            self._file = os.fdopen(descriptor, "w", encoding="utf-8")

    def write(self, event: str, **fields: Any) -> None:
        line = json.dumps({"at": time.time(), "event": event, **fields}, default=str)
        print(line, flush=True)
        if self._file is not None:
            self._file.write(line + "\n")
            self._file.flush()

    def close(self) -> None:
        if self._file is not None:
            self._file.close()


class DemoOnlyProxy:
    """A loopback ``CONNECT`` proxy that reaches the allowed hosts and nothing else.

    It passes the encrypted bytes through and never sees what is inside them.
    """

    def __init__(
        self,
        record: Record,
        *,
        allowed: frozenset[str] = DEMO_FUTURES_HOSTS,
        upstream: str | None = None,
        port: int = 443,
    ) -> None:
        self._record = record
        self._allowed = allowed
        self._upstream = upstream
        self._port = port
        self._server: asyncio.Server | None = None
        self._tunnels: set[asyncio.Task[None]] = set()
        self.reached: Counter[str] = Counter()
        self.refused: Counter[str] = Counter()

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0, limit=_HEADER_LIMIT)
        return f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
        for task in tuple(self._tunnels):
            task.cancel()
        await asyncio.gather(*self._tunnels, return_exceptions=True)
        if self._server is not None:
            await self._server.wait_closed()

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tunnels.add(task)
        try:
            await self._serve(reader, writer)
        except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            self._tunnels.discard(task)
            writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), _CONNECT_TIMEOUT_SECS)
        method, _, rest = head.split(b"\r\n", 1)[0].decode("latin-1").partition(" ")
        target = rest.partition(" ")[0]
        host, _, port = target.rpartition(":")
        if method != "CONNECT" or host.lower() not in self._allowed or port != str(self._port):
            # A plain request names its host in the target: record that much of it.
            name = (host or target)[:200]
            self.refused[name] += 1
            self._record.write("host_refused", host=name, method=method[:16])
            writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return
        host = host.lower()
        try:
            venue_reader, venue_writer = await asyncio.wait_for(
                self._open(host), _CONNECT_TIMEOUT_SECS
            )
        except (OSError, TimeoutError, SmokeRefused) as error:
            self._record.write("host_unreachable", host=host, reason=type(error).__name__)
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return
        if not self.reached[host]:
            self._record.write("host_reached", host=host)
        self.reached[host] += 1
        try:
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            await _join(reader, writer, venue_reader, venue_writer)
        finally:
            venue_writer.close()

    async def _open(self, host: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if self._upstream is None:
            return await asyncio.open_connection(host, self._port)
        parts = urlsplit(self._upstream)
        reader, writer = await asyncio.open_connection(parts.hostname, parts.port or 80)
        lines = [f"CONNECT {host}:{self._port} HTTP/1.1", f"Host: {host}:{self._port}"]
        if parts.username is not None:
            pair = f"{unquote(parts.username)}:{unquote(parts.password or '')}".encode()
            lines.append(f"Proxy-Authorization: Basic {base64.b64encode(pair).decode()}")
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        try:
            await writer.drain()
            answer = await reader.readuntil(b"\r\n\r\n")
            if answer.split(b" ", 2)[1:2] != [b"200"]:
                raise SmokeRefused("the venue proxy refused the tunnel")
        except BaseException:
            writer.close()
            raise
        return reader, writer


async def _join(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    venue_reader: asyncio.StreamReader,
    venue_writer: asyncio.StreamWriter,
) -> None:
    async def pump(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
        while data := await source.read(64 * 1024):
            sink.write(data)
            await sink.drain()

    pumps = [
        asyncio.create_task(pump(client_reader, venue_writer)),
        asyncio.create_task(pump(venue_reader, client_writer)),
    ]
    try:
        await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in pumps:
            task.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)


class Flow:
    """What the round does next, given what the venue answered.

    ``next_action`` names, once each, ``rest``, ``query``, ``cancel``, ``enter`` and
    ``close``. Any answer the round does not expect ends it as failed: no order is sent
    again.
    """

    def __init__(self, record: Record) -> None:
        self._action: str | None = None
        self._record = record
        self.done: list[str] = []
        self.failure: str | None = None
        self._waiting_for = "price"

    @property
    def finished(self) -> bool:
        return self.failure is not None or len(self.done) == len(STEPS)

    def next_action(self) -> str | None:
        action, self._action = self._action, None
        return None if self.failure is not None else action

    def fail(self, reason: str) -> None:
        if not self.finished:
            self.failure = reason
            self._record.write("failed", reason=reason, waiting_for=self._waiting_for)

    def _pass(self, step: str, following: str | None, action: str | None, **facts: Any) -> None:
        if self.finished or self._waiting_for != step:
            return
        if step != "price":
            self.done.append(step)
            self._record.write(step, **facts)
        self._waiting_for = following or ""
        self._action = action

    def priced(self) -> None:
        self._pass("price", "rested", "rest")

    def accepted(self, purpose: str, **facts: Any) -> None:
        if purpose == "rest":
            self._pass("rested", "queried", "query", **facts)

    def queried(self, **facts: Any) -> None:
        self._pass("queried", "cancelled", "cancel", **facts)

    def canceled(self, purpose: str, **facts: Any) -> None:
        if purpose == "rest" and self._waiting_for == "cancelled":
            self._pass("cancelled", "entered", "enter", **facts)
        else:
            self.fail(f"the {purpose} order was cancelled unexpectedly")

    def filled(self, purpose: str, *, complete: bool, **facts: Any) -> None:
        if purpose == "rest":
            self.fail("the order that had to rest was filled")
        elif complete and purpose == "enter":
            self._pass("entered", "closed", "close", **facts)
        elif complete and purpose == "close":
            self._pass("closed", None, None, **facts)

    def refused(self, purpose: str, reason: str) -> None:
        self.fail(f"the {purpose} order was refused: {reason}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--send", action="store_true", help="trade on Demo")
    mode.add_argument(
        "--read-account", action="store_true", help="two signed reads on Demo; no order"
    )
    parser.add_argument("--i-understand-this-sends-orders", action="store_true", dest="confirmed")
    parser.add_argument("--key-id")
    parser.add_argument("--tenant-id")
    parser.add_argument("--vault-dir", type=Path, default=Path.home() / ".arx" / "vault")
    parser.add_argument("--result-file", type=Path)
    parser.add_argument("--pair", default="ETH-USDT")
    parser.add_argument("--max-notional", type=Decimal, default=Decimal(150))
    parser.add_argument("--timeout-secs", type=float, default=120.0)
    return parser.parse_args(argv)


def require_named(args: argparse.Namespace, *names: str) -> None:
    missing = ["--" + n.replace("_", "-") for n in names if getattr(args, n) in (None, "")]
    if missing:
        raise SmokeRefused("missing " + ", ".join(missing))


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.send and not args.read_account:
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "pair": args.pair,
                    "steps": list(STEPS),
                    "hosts_allowed": sorted(DEMO_FUTURES_HOSTS),
                    "note": "nothing was sent and no connection was opened",
                }
            )
        )
        return 0
    try:
        if args.send and not args.confirmed:
            raise SmokeRefused("--send needs --i-understand-this-sends-orders")
        require_named(args, "key_id", "tenant_id", *(["result_file"] if args.send else []))
        record = Record(args.result_file)
    except (SmokeRefused, OSError) as error:
        print(json.dumps({"outcome": "refused", "reason": str(error)}))
        return 2
    try:
        return asyncio.run((_send if args.send else _read_account)(args, record))
    except SmokeRefused as error:
        record.write("outcome", outcome="refused", reason=str(error))
        return 2
    finally:
        record.close()


def _stop_probe() -> Any:
    """The stop probe beside this file: its checks before a run and its cleanup."""
    name = "binance_demo_stop_probe"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, Path(__file__).resolve().with_name(f"{name}.py")
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def _account_reader(args: argparse.Namespace, credential: dict, route: VenueProxy) -> Any:
    from custos.engines.nautilus.ledger_http import venue_opener

    stop = _stop_probe()
    transport = stop.SignedRest(
        stop.base_url_for("demo"),
        api_key=str(credential["api_key"]),
        api_secret=str(credential["api_secret"]),
        opener=venue_opener(route),
    )
    reader = stop.Probe(
        stop.Venue(transport, stop.Journal(None)),
        stop.Settings(symbol=args.pair.replace("-", ""), max_position_notional=args.max_notional),
        now_ms=lambda: int(time.time() * 1000),
        sleep=time.sleep,
        monotonic=time.monotonic,
    )

    def set_offset(offset_ms: int) -> None:
        transport.offset_ms = offset_ms

    try:
        reader.preflight(set_offset)
    except (stop.ProbeRefused, stop.StageFailed, stop.TransportFailure) as error:
        raise SmokeRefused(f"the Demo account is not ready: {error}") from error
    return reader


def _credential(args: argparse.Namespace) -> dict:
    from custos.core.per_key_vault import PerKeyVault

    return PerKeyVault(
        vault_dir=args.vault_dir.expanduser(),
        tenant_id=args.tenant_id,
        initiator="binance-demo-adapter-smoke",
    ).decrypt(args.key_id)


def account_facts(futures: Any, spot: Any) -> dict[str, Any]:
    """What the two reads say, without the account number."""
    futures = futures if isinstance(futures, dict) else {}
    uid = spot.get("uid") if isinstance(spot, dict) else None
    return {
        "account_number_readable": type(uid) is int and uid > 0,
        "one_way_positions": futures.get("dualSidePosition") is False,
        "single_asset_margin": futures.get("multiAssetsMargin") is False,
    }


async def _read_account(args: argparse.Namespace, record: Record) -> int:
    from custos.core.venue_proxy import VenueProxy, venue_proxy_from_environment
    from custos.engines.nautilus.ledger_http import venue_opener

    stop, credential = _stop_probe(), _credential(args)
    secret = str(credential["api_secret"])
    key_type = "ED25519" if secret.startswith("-----BEGIN") else "HMAC"
    upstream = venue_proxy_from_environment(os.environ)
    proxy = DemoOnlyProxy(
        record,
        allowed=DEMO_FUTURES_HOSTS | {DEMO_SPOT_HOST},
        upstream=upstream.url if upstream else None,
    )
    opener = venue_opener(VenueProxy.parse(await proxy.start()))

    def read(host: str, path: str, clock: str) -> Any:
        def get(target: str, headers: dict[str, str]) -> Any:
            request = urllib.request.Request(f"https://{host}{target}", headers=headers)
            with opener.open(request, timeout=10) as response:
                return json.loads(response.read(1 << 22))

        query = f"recvWindow=5000&timestamp={get(clock, {})['serverTime']}"
        signature = quote(stop.sign(query, secret, key_type), safe="")
        return get(
            f"{path}?{query}&signature={signature}",
            {"X-MBX-APIKEY": str(credential["api_key"])},
        )

    answers: dict[str, Any] = {}
    try:
        for name, host, path, clock in (
            ("futures", "demo-fapi.binance.com", "/fapi/v1/accountConfig", "/fapi/v1/time"),
            ("spot", DEMO_SPOT_HOST, "/api/v3/account", "/api/v3/time"),
        ):
            try:
                answers[name] = await asyncio.to_thread(read, host, path, clock)
            except urllib.error.HTTPError as error:
                record.write("read_refused", read=name, status=error.code)
            except (OSError, ValueError, KeyError) as error:
                record.write("read_failed", read=name, reason=type(error).__name__)
    finally:
        await proxy.stop()
    record.write("account", **account_facts(answers.get("futures"), answers.get("spot")))
    return 0 if len(answers) == 2 else 1


async def _send(args: argparse.Namespace, record: Record) -> int:
    from custos.core.venue_proxy import VenueProxy, venue_proxy_from_environment

    credential = _credential(args)
    upstream = venue_proxy_from_environment(os.environ)
    proxy = DemoOnlyProxy(record, upstream=upstream.url if upstream else None)
    record.write("start", pair=args.pair, route=upstream.redacted if upstream else "direct")
    route = VenueProxy.parse(await proxy.start())
    cleanup: dict[str, Any] = {}
    try:
        reader = await asyncio.to_thread(_account_reader, args, credential, route)
        record.write("account_ready", quantity=reader.sizing.position)
        # Only what the clients connect to from here on is evidence about them.
        by_reader = dict(proxy.reached)
        proxy.reached.clear()
        flow = Flow(record)
        try:
            await _trade(args, credential, route, reader, flow, record)
        except Exception as error:
            # The message could carry what the clients were built with; its kind cannot.
            flow.fail(f"the round broke off: {type(error).__name__}")
        finally:
            by_clients = dict(proxy.reached)
            cleanup = await asyncio.to_thread(reader.clean_up, everything=True)
            record.write("cleanup", **cleanup)
    finally:
        await proxy.stop()
    if not flow.finished:
        flow.fail("the round did not finish")
    if proxy.refused:
        flow.fail("a client tried a host that is not Demo")
    missing = DEMO_FUTURES_HOSTS - set(by_clients)
    if missing:
        flow.fail(f"the clients never connected to {', '.join(sorted(missing))}")
    passed = flow.failure is None and not proxy.refused and not missing and cleanup.get("ok")
    record.write(
        "outcome",
        outcome="passed" if passed else "failed",
        steps=flow.done,
        failure=flow.failure,
        hosts_reached_by_clients=by_clients,
        hosts_reached_by_checks=by_reader,
        hosts_refused=dict(proxy.refused),
        account_flat=bool(cleanup.get("ok")),
    )
    return 0 if passed else 1


async def _trade(
    args: argparse.Namespace,
    credential: dict,
    route: VenueProxy,
    reader: Any,
    flow: Flow,
    record: Record,
) -> None:
    """Run a node with the clients the ``testnet`` mode builds, and drive the round."""
    from nautilus_trader.common import Environment
    from nautilus_trader.config import LoggerConfig
    from nautilus_trader.live import LiveNode
    from nautilus_trader.model import (
        InstrumentId,
        OrderSide,
        Price,
        Quantity,
        TimeInForce,
        TraderId,
    )
    from nautilus_trader.trading import Strategy, StrategyConfig

    from custos.engines.nautilus import venue_binance as venue

    stop = _stop_probe()
    spec = {
        "connector": "binance_perpetual",
        "trading_mode": "testnet",
        "pairs": [args.pair],
        "leverage": 1,
    }
    instrument_id = InstrumentId.from_str(venue.build_instrument_id_strings(spec)[0])
    answers: SimpleQueue[tuple[str, Any]] = SimpleQueue()

    class Round(Strategy):
        """Hands every answer to the loop below; decides nothing itself."""

        def on_start(self) -> None:
            self.subscribe_quotes(instrument_id)

        def on_quote(self, _tick) -> None:
            answers.put(("price", None))

        def on_order_accepted(self, event) -> None:
            answers.put(("accepted", event))

        def on_order_canceled(self, event) -> None:
            answers.put(("canceled", event))

        def on_order_filled(self, event) -> None:
            answers.put(("filled", event))

        def on_order_rejected(self, event) -> None:
            answers.put(("refused", event))

        def on_order_denied(self, event) -> None:
            answers.put(("refused", event))

        def on_order_cancel_rejected(self, event) -> None:
            answers.put(("refused", event))

        def on_order_expired(self, event) -> None:
            answers.put(("canceled", event))

    strategy = Round(
        StrategyConfig(use_uuid_client_order_ids=True, use_hyphens_in_client_order_ids=False)
    )
    rules, wanted = reader.rules, reader.sizing.position
    quantity = Quantity.from_str(stop.fmt(wanted, rules.step_size))
    orders: dict[str, Any] = {}
    filled: dict[str, Decimal] = {}

    async def act(action: str) -> None:
        if action == "rest":
            price = await asyncio.to_thread(reader.last_price)
            resting = stop.stop_below(price, _REST_BELOW, rules.tick_size)
            order = strategy.order_factory.limit(
                instrument_id=instrument_id,
                order_side=OrderSide.BUY,
                quantity=quantity,
                price=Price.from_str(stop.fmt(resting, rules.tick_size)),
                time_in_force=TimeInForce.GTC,
                post_only=True,
            )
        elif action == "query":
            strategy.query_order(orders["rest"])
            # The engine tells a strategy nothing when a query changes nothing, so the
            # venue's own list is read as well.
            resting_now = await asyncio.to_thread(reader.open_orders)
            if len(resting_now) == 1:
                flow.queried(status=resting_now[0].get("status"))
            else:
                flow.fail(f"the venue lists {len(resting_now)} resting orders, not one")
            return
        elif action == "cancel":
            strategy.cancel_order(orders["rest"].client_order_id)
            return
        else:
            order = strategy.order_factory.market(
                instrument_id=instrument_id,
                order_side=OrderSide.BUY if action == "enter" else OrderSide.SELL,
                quantity=quantity,
                reduce_only=action == "close",
            )
        orders[action] = order
        strategy.submit_order(order)

    def take(kind: str, event: Any) -> None:
        if kind == "price":
            flow.priced()
            return
        purpose = next(
            (
                name
                for name, order in orders.items()
                if order.client_order_id == event.client_order_id
            ),
            "unknown",
        )
        if kind == "accepted":
            flow.accepted(purpose)
        elif kind == "canceled":
            flow.canceled(purpose)
        elif kind == "refused":
            flow.refused(purpose, str(event.reason))
        else:
            filled[purpose] = filled.get(purpose, Decimal(0)) + Decimal(str(event.last_qty))
            flow.filled(
                purpose,
                complete=filled[purpose] == wanted,
                quantity=filled[purpose],
                price=event.last_px,
            )

    name = "binance-demo-smoke"
    client = venue.client_name(spec)
    node = (
        LiveNode.builder(name, TraderId("CUSTOS-SMOKE"), Environment.LIVE)
        .with_logging(LoggerConfig(bypass_logging=True))
        .with_reconciliation(True)
        .add_data_client(
            client,
            venue.data_client_factory(),
            venue.build_data_client_config_for_mode(spec, credential, "testnet", proxy=route),
        )
        .add_exec_client(
            client,
            venue.exec_client_factory(),
            venue.build_exec_client_config_testnet(spec, credential, proxy=route),
        )
        .build()
    )
    node.add_strategy(strategy)
    handle = node.handle()
    running = asyncio.create_task(node.run_async())
    try:
        async with asyncio.timeout(args.timeout_secs):
            while not flow.finished and not running.done():
                while not answers.empty():
                    take(*answers.get())
                if (action := flow.next_action()) is not None:
                    await act(action)
                await asyncio.sleep(_POLL_SECS)
    except TimeoutError:
        flow.fail(f"no answer within {args.timeout_secs:g} seconds")
    finally:
        handle.stop()
        try:
            await running
        finally:
            node.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
