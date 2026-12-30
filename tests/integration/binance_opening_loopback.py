"""Signed opening on either a node double or LiveNode with a loopback exchange."""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from custos.cli._daemon import _build_runner_safety_boundary_factory
from custos.core.engine_protocol import EngineLifecycleAuthority
from custos.core.platform_process_fence import PlatformProcessRegistry
from custos.core.runner_fact import RunnerFactEmitter
from custos.core.runner_fact_producer import observe_pending_opening_release
from custos.engines.nautilus import host as host_module
from custos.engines.nautilus.binance_account_uid import BinanceAccountUids
from custos.engines.nautilus.binance_ledger import BinanceVenueLedgerSource
from custos.engines.nautilus.platform_account_identity import PlatformExecutionProcessFence
from tests.cli.test_runner_safety_daemon_composition import _Resolver
from tests.fixtures.fake_live_node import FakeLiveNodeType
from tests.test_binance_account_uid import Opener
from tests.test_binance_opening_inventory import Venue, account
from tests.test_nt_trading_node_host import _credential

ACCOUNT_UID = 700000001
BALANCE = "1000"


@asynccontextmanager
async def opening_host(
    home,
    store,
    verified,
    capability,
    artifact,
    toolkit,
    *,
    registry=None,
    exchange=None,
    policy_resolver=None,
    expect_flat=True,
    recover=False,
):
    """Use a real process lease, clock, order gate and signed SQLite outbox."""
    spec = verified.command.to_runtime_spec().model_dump(mode="python")
    assert spec["connector"] == "binance_perpetual" and spec["trading_mode"] == "live"
    instance = str(verified.command.deployment_instance_id)
    credential = _credential()
    uids = BinanceAccountUids(opener=Opener({"uid": ACCOUNT_UID}))
    await uids.require(spec, credential)
    venue = Venue({"account": account(usdt=BALANCE)})
    owns_registry = registry is None
    if owns_registry:
        registry = PlatformProcessRegistry.initialize(home / "authority", host_scope_id=uuid4())
    try:
        registry.register_store(store)
        with pytest.MonkeyPatch.context() as patch:
            if exchange is None:
                patch.setattr(host_module, "LiveNode", FakeLiveNodeType)
            else:
                exchange.bind(patch, mode="live")
            if hasattr(exchange, "read_ledger"):
                patch.setattr(
                    BinanceVenueLedgerSource,
                    "_request_json",
                    lambda _self, url, *, headers: exchange.read_ledger(url),
                )
            else:
                for name in (
                    "opening_account",
                    "opening_account_config",
                    "opening_orders",
                    "opening_algo_orders",
                ):
                    patch.setattr(
                        BinanceVenueLedgerSource,
                        name,
                        lambda _self, _name=name: getattr(venue, _name)(),
                    )
                patch.setattr(
                    BinanceVenueLedgerSource,
                    "server_time_ms",
                    lambda _: time.time_ns() // 1_000_000,
                )

            host = host_module.NtTradingNodeHost(
                tenant_id=verified.command.tenant_id,
                runner_id=str(verified.command.runner_id),
                runner_fact_emitter=RunnerFactEmitter(store._outbox, store._identity, lambda: None),
                capability_receipt=capability,
                runtime_toolkit_identity=toolkit,
                runner_safety_boundary_factory=_build_runner_safety_boundary_factory(
                    state_store=store, safety_policy_resolver=policy_resolver or _Resolver()
                ),
                venue_account_uids=uids,
                platform_process_fence=PlatformExecutionProcessFence(registry, store),
                state_store=store,
                state_root=home,
            )
            if exchange is None:
                patch.setattr(
                    host,
                    "runner_fact_risk_snapshot",
                    AsyncMock(return_value=(Decimal(BALANCE), ())),
                )
                patch.setattr(host, "get_engine_status", AsyncMock(return_value=None))
                patch.setattr(host, "deployment_ready", AsyncMock(return_value=True))
            try:
                if recover:
                    await recover_native(
                        host, store, verified, capability, spec, credential, artifact, uids, patch
                    )
                else:
                    await host.deploy(spec, credential, artifact)
                if exchange is not None:
                    receipt = await host.wait_ready(
                        EngineLifecycleAuthority.from_verified_command(verified), timeout_secs=25
                    )
                    assert receipt.checks.ready and exchange.asked("GET", "/fapi/v1/symbolConfig")
                    print(
                        "Native node verified the configured leverage and reached readiness",
                        flush=True,
                    )
                yield host
            finally:
                if host.attached(instance):
                    await host.stop(instance)
                if exchange is not None and expect_flat:
                    assert not exchange.asked("POST", "/fapi/v1/order")
    finally:
        if owns_registry:
            registry.close()


async def recover_native(
    host, store, verified, capability, spec, credential, artifact, uids, patch
):
    from custos.cli._daemon import _build_engine_lifecycle, _position_takeover
    from custos.engines.nautilus import binance_key_restrictions
    from tests.engines.nautilus.test_binance_key_restrictions import _accepted, _json_opener
    from tests.live_admission_fixture import Admitting

    patch.setattr(
        binance_key_restrictions, "venue_opener", lambda _proxy: _json_opener(_accepted())
    )
    takeover = _position_takeover(
        "nautilus",
        state_store=store,
        capability=capability,
        fact_emitter=host._runner_fact_emitter,
        venue_proxy=None,
        host=host,
    )
    supervisor = _build_engine_lifecycle(
        engine="nautilus",
        host=host,
        state_store=store,
        live_admission=Admitting(),
        venue_proxy=None,
        venue_account_uids=uids,
        position_takeover=takeover,
    )
    await supervisor.apply(
        delivery_id="restart",
        verified=verified,
        runtime_spec=spec,
        credential=credential,
        artifact=artifact,
        entry="startup_recovery",
    )
    assert takeover is not None
    differences = await takeover.differences(
        verified=verified, runtime_spec=spec, credential=credential
    )
    assert not differences, differences
    print(
        "The venue and the recovered node agree on protection before any request to resume",
        flush=True,
    )


def gate(host, store, verified):
    instance = str(verified.command.deployment_instance_id)
    lease = host._platform_process_leases[instance]
    return store.load_opening_gate_state_sync(lease.authority, lease)


async def record_start(host, store, verified, delivery_id):
    assert gate(host, store, verified) == "awaiting_release"
    store.hold_start_facts(verified)
    authority = EngineLifecycleAuthority.from_verified_command(verified)
    start = await host.observe_start_equity(authority)
    await store.commit_applied_and_enqueue_lifecycle(
        delivery_id=delivery_id,
        verified=verified,
        engine_handle=str(authority.deployment_instance_id),
        observed_status="ready",
        start_equity=start,
    )
    batches = [json.loads(r.payload) for r in await store._outbox.pending()]
    assert [[f["kind"] for f in row["facts"]] for row in batches] == [
        ["equity_snapshot", "position_snapshot"],
        ["RunnerDeploymentLifecycleFact.v1"],
    ]
    equity = batches[0]["facts"][0]
    assert equity["amount"] == BALANCE and equity["trading_gate"] == "awaiting_release"
    assert equity["account_inventory"]["inventory_complete"]
    assert gate(host, store, verified) == "awaiting_release"
    return equity


async def observe_release(host, store, verified, authenticator, capability):
    (deployment,) = host.runner_fact_deployments()
    assert gate(host, store, verified) == "awaiting_release"
    await asyncio.sleep(5.1)
    await observe_pending_opening_release(
        deployment,
        host=host,
        state_store=store,
        authenticator=authenticator,
        manifest=capability.capability_manifest,
    )
    assert gate(host, store, verified) == "released"
    batch = json.loads((await store._outbox.pending())[-1].payload)
    (fact,) = batch["facts"]
    assert fact["kind"] == "RunnerOpeningReleaseFact.v1" and fact["outcome"] == "acknowledged"
    return fact
