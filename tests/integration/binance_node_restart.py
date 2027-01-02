"""Crash a native strategy after its stop is accepted. Keep the exchange alive."""

from __future__ import annotations

import asyncio
import hashlib
import json
import multiprocessing
import os
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from custos.artifacts.archive import quarantine_wheel
from custos.artifacts.policy import ArchiveLimitsV1
from custos.cli._daemon import _runner_fact_authority
from custos.contracts.deployment import canonical_deployment_spec_digest
from custos.core.platform_process_fence import PlatformProcessRegistry
from custos.core.runner_safety_policy import DurableRunnerSafetyPolicyResolver
from custos.core.toolkit_identity import observe_runtime_toolkit_identity
from custos.engines.nautilus.runtime_loader import NautilusRuntimeEntryPointLoaderV1
from tests.fixtures.binance_futures_loopback import BinanceFuturesLoopback
from tests.fixtures.binance_trading_loopback import TradingLoopback, exercise_protected_entry
from tests.fixtures.toolkit_identity import release_artifact
from tests.integration.binance_opening_loopback import (
    ACCOUNT_UID,
    BALANCE,
    gate,
    observe_release,
    opening_host,
    record_start,
)
from tests.test_binance_opening_host import MANIFEST_DIGEST, manifest
from tests.test_live_admission_runtime import live_command
from tests.test_nt_trading_node_host import _FactCapabilityReceipt
from tests.test_runner_fact_store import INSTANCE_ID, _runner_fact_store
from tests.test_runner_opening_release_command import local_release, record_desired, signed
from tests.test_runner_policy_runtime import _verified_policy

CRASH = 86


class VenueClient:
    """Control of the synthetic clock and prices only. Venue traffic uses HTTP and WS."""

    bind = BinanceFuturesLoopback.bind

    def __init__(self, port, pipe):
        self.port = port
        self.pipe = pipe

    def ask(self, name, *args):
        self.pipe.send((name, args))
        if not self.pipe.poll(10):
            raise TimeoutError(name)
        return self.pipe.recv()

    def read_ledger(self, url):
        from http.client import HTTPConnection
        from urllib.parse import parse_qs, urlencode, urlsplit

        parsed = urlsplit(url)
        path = parsed.path
        if path == "/fapi/v1/income":
            # Pass the time window, never credentials or the signed query.
            params = parse_qs(parsed.query)
            span = {key: int(params[key][0]) for key in ("startTime", "endTime")}
            path += "?" + urlencode(span)
        client = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            client.request("GET", path)
            response = client.getresponse()
            assert response.status == 200
            return json.loads(response.read())
        finally:
            client.close()

    def asked(self, *args):
        return self.ask("asked", *args)

    @property
    def orders(self):
        return self.ask("orders")

    @property
    def price(self):
        return self.ask("price")

    @property
    def wallet(self):
        return self.ask("wallet")

    async def feed(self, n):
        self.ask("feed", n)

    async def mark(self):
        self.ask("mark")


def artifact(root, home, command):
    from custos_toolkit.contracts.strategy_execution import (
        StrategyExecutionContextV1,
        canonical_json_digest,
        deep_freeze_json,
    )

    layers = root / "layers"
    description = json.loads((layers / "strategy-manifest-v1.json").read_bytes())
    reference = json.loads((layers / "strategy-artifact-ref-v1.json").read_bytes())
    wheel = next(layers.glob("*.whl")).read_bytes()
    assert hashlib.sha256(wheel).hexdigest() == reference["artifact_sha256"]
    quarantine = quarantine_wheel(
        wheel,
        entry_point=description["entry_point"],
        entry_point_group=description["entry_point_group"],
        limits=ArchiveLimitsV1(),
        quarantine_parent=home,
        required_runtime_artifacts=description["runtime_artifacts"],
    )
    settings = {}
    ctx = StrategyExecutionContextV1(
        engine="nautilus",
        trading_mode="live",
        deployment_instance_id=command.deployment_instance_id,
        deployment_spec_id=command.deployment_spec_id,
        deployment_spec_digest=command.deployment_spec_digest,
        effective_config_digest=canonical_json_digest(settings),
        generation=command.generation,
    )

    def fresh():
        return NautilusRuntimeEntryPointLoaderV1().load(
            activation_root=quarantine.root,
            entry_point=quarantine.verified_entry_point,
            effective_config=deep_freeze_json(settings),
            execution_context=ctx,
        )

    bom = json.loads((layers / "strategy-release-bom-v1.json").read_bytes())
    return release_artifact(fresh, bom=bom)


async def start(
    home,
    registry,
    venue,
    recover,
    root,
    *,
    after_recovery=None,
    expected_fills=1,
    verify_restart=None,
):
    cap = _FactCapabilityReceipt()
    cap.capability_manifest = manifest()
    cap.manifest_digest = MANIFEST_DIGEST
    outbox, store = _runner_fact_store(home / "state.sqlite3")
    store._authority_resolver = lambda v: _runner_fact_authority(cap, v)
    if recover:
        v = await store.load_durable_desired_command(INSTANCE_ID)
    else:

        def mutate(event):
            payload = event["payload"]
            spec = payload["deployment_spec"]
            spec["execution_config"]["leverage"] = 3
            spec["execution_config"]["nautilus_config"] = {
                "venue": {"binance_uid": str(ACCOUNT_UID)},
                "reconciliation_lookback_mins": 45,
            }
            payload["deployment_spec_digest"] = canonical_deployment_spec_digest(spec)

        v = live_command(mutate_event=mutate)[2]
        await record_desired(store, v)
        policy = _verified_policy(
            Ed25519PrivateKey.generate(),
            trading_mode="live",
            tenant_id=v.command.tenant_id,
            runner_id=v.command.runner_id,
            expires_at="2030-01-01T00:00:00Z",
            max_order="100",
            max_total="1000",
        )
        await store.record_verified_runner_safety_policy(policy)
    cap.runner_id = v.command.runner_id
    package = artifact(root, home, v.command)
    if not recover:
        await store.record_artifact_activation(
            verified=v,
            activation_id=package.activation_id,
            artifact_identity_digest=hashlib.sha256(
                (root / "layers/strategy-artifact-ref-v1.json").read_bytes()
            ).hexdigest(),
            artifact_authority_digest=hashlib.sha256(
                (root / "layers/strategy-release-statement-v1.json").read_bytes()
            ).hexdigest(),
        )
    async with opening_host(
        home,
        store,
        v,
        cap,
        package,
        lambda: observe_runtime_toolkit_identity(root / "toolkit-identity.json"),
        registry=registry,
        exchange=venue,
        policy_resolver=DurableRunnerSafetyPolicyResolver(store),
        expect_flat=False,
        recover=recover,
    ) as host:
        if not recover:
            equity = await record_start(host, store, v, "opening")
            auth, subject, event = local_release(v)
            event["payload"].update(
                basis_amount=BALANCE,
                opening_valuation_event_id=equity["event_id"],
                account_identity=equity["account_inventory"]["observations"]["identity"]["rows"][0],
            )
            event["occurred_at"] = event["payload"]["issued_at"] = equity["observed_at"]
            await store.record_opening_release(
                auth, subject=subject, signed_envelope=signed(subject, event)
            )
            await observe_release(host, store, v, auth, cap)
            await exercise_protected_entry(venue, host, store, v)
            print("Abrupt exit after the original stop", flush=True)
            os._exit(CRASH)
        await (verify_restart or verify_recovery)(host, store, v, venue)
        if after_recovery is not None:
            await after_recovery(host, store, v, venue)
        assert (
            sum(
                f["kind"] == "execution_fill"
                for row in await outbox.pending()
                for f in json.loads(row.payload)["facts"]
            )
            == expected_fills
        )


async def verify_recovery(host, store, verified, venue, observed=None):
    from decimal import Decimal

    from nautilus_trader.model import InstrumentId, OrderSide, Price, Quantity

    from custos.core.reduce_only import REDUCE_ONLY_REFUSAL
    from custos.engines.nautilus.binance_ledger import venue_client_order_id
    from tests.fixtures.binance_trading_loopback import signed_payloads

    identity = verified.command.deployment_instance_id
    instance = str(identity)
    assert gate(host, store, verified) == "released"
    assert not host.takeover_in_progress(instance)
    restriction = store.load_reduce_only_sync(identity)
    assert restriction and restriction.cause == "takeover"
    assert "reduce_only" in host.new_exposure_refusals(instance)
    books = await store.load_takeover_books(identity)
    (lot,) = books.lots
    assert lot.side == "buy" and lot.quantity == Decimal("0.001")
    assert host.engine_positions(instance) == ((lot.position_id, lot.instrument_id, lot.quantity),)
    (working,) = [order for order in books.orders if not order.released]
    runtime = host._active_nodes[instance]
    (stop,) = runtime.cache.orders_open()
    assert str(stop.client_order_id) == working.client_order_id and working.protective
    assert stop.is_reduce_only and str(stop.side) == "SELL"
    assert stop.quantity.as_decimal() == lot.quantity
    assert Decimal(str(stop.trigger_price)) == Decimal("58929.3")
    assert str(stop.venue_order_id) == "552"
    assert len(venue.orders) == 2
    assert (
        venue_client_order_id(working.client_order_id, futures=True)
        == venue.orders[1]["clientAlgoId"]
    )
    (strategy,) = runtime.strategies
    assert list(strategy._contexts[stop.instrument_id].order_tracker.exchange_sl_order_ids) == [
        stop.client_order_id
    ]
    # The new attempt must be refused by the local order gate, not by the exchange.
    attempted = strategy.order_factory.limit(
        InstrumentId.from_str(lot.instrument_id),
        OrderSide.BUY,
        Quantity.from_str("0.001"),
        Price.from_str("60000.0"),
    )
    strategy.submit_order(attempted)
    refusals = [
        f["structured_fields"]["reason_code"]
        for payload in await signed_payloads(store, observed)
        for f in json.loads(payload)["facts"]
        if f.get("message") == "order_refused"
        and f.get("structured_fields", {}).get("client_order_id") == str(attempted.client_order_id)
    ]
    assert refusals == [REDUCE_ONLY_REFUSAL], refusals
    assert await store.load_takeover_books(identity) == books
    await venue.mark()
    equity, positions = await host.runner_fact_risk_snapshot(instance, "USDT")
    assert equity == venue.wallet == Decimal("999.9759472") and len(positions) == 1
    print(
        "Confirmed original stop 552, 0.001 BTC, 999.9759472 USDT and local reduce-only rejection",
        flush=True,
    )


def worker(home, binding, port, pipe, recover, run, context):
    registry = PlatformProcessRegistry.open_registered(binding)
    try:
        work = run(home, registry, VenueClient(port, pipe), recover, context)
        if asyncio.iscoroutine(work):
            asyncio.run(work)
        else:
            assert work == 0
    finally:
        registry.close()


def stage(home, binding, market, recover, run, payload, *, expected_orders=2, timeout=120):
    context = multiprocessing.get_context("spawn")
    reader, child = context.Pipe()
    process = context.Process(
        target=worker, args=(home, binding, market.port, child, recover, run, payload)
    )
    process.start()
    child.close()
    deadline = time.monotonic() + timeout
    try:
        while process.is_alive() and time.monotonic() < deadline:
            if not reader.poll(0.25):
                continue
            try:
                name, args = reader.recv()
            except EOFError:
                break
            if name in ("feed", "mark"):
                value = asyncio.run(getattr(market, name)(*args))
            elif name == "lose_stop":
                value = market.lose_stop()
            elif name == "asked":
                value = market.asked(*args)
            else:
                assert name in ("orders", "price", "wallet")
                value = getattr(market, name)
            reader.send(value)
        process.join(5)
    finally:
        reader.close()
        if process.is_alive():
            process.kill()
            process.join()
    print(
        "Worker",
        process.pid,
        "recovery",
        recover,
        "exit",
        process.exitcode,
        "orders",
        len(market.orders),
        flush=True,
    )
    assert process.exitcode == (0 if recover else CRASH)
    assert len(market.orders) == expected_orders


def run_pair(home, run, payload, *, recovery_timeout=120):
    registry = PlatformProcessRegistry.initialize(home / "authority", host_scope_id=uuid4())
    binding = registry.binding
    registry.close()
    with TradingLoopback() as market:
        stage(home, binding, market, False, run, payload)
        original = market.protection.copy()
        submitted = list(market.orders)
        stage(home, binding, market, True, run, payload, timeout=recovery_timeout)
        assert market.protection == original and market.orders == submitted
        assert not any(
            method == "DELETE" and "order" in path.lower() for method, path in market.requests
        )
        assert market.asked("GET", "/fapi/v1/userTrades") >= 1


def main():
    root = Path(os.environ["CUSTOS_LOCAL_CANDIDATE"]).resolve(strict=True)
    with tempfile.TemporaryDirectory() as tmp:
        run_pair(Path(tmp).resolve(), start, root)


if __name__ == "__main__":
    main()
