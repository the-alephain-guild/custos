"""The host reads one Binance account for one signed deployment, and only that one."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("nautilus_trader")

from custos.core.engine_protocol import EngineLifecycleAuthority
from custos.core.runner_fact import (
    binance_opening_inventory_contract,
    runner_fact_capability_shape,
)
from custos.core.runner_fact_producer import RunnerFactProductionLoop
from custos.engines.nautilus import host as host_module
from custos.engines.nautilus.binance_account_uid import BinanceAccountUids
from custos.engines.nautilus.binance_ledger import BinanceVenueLedgerSource
from custos.engines.nautilus.opening_inventory import InventoryUnavailable
from tests.engines.nautilus.test_runner_safety_execution_boundary import _GatedStrategy
from tests.fixtures.fake_live_node import FakeLiveNodeType
from tests.fixtures.platform_opening import closed_platform_runtime
from tests.test_binance_account_uid import Opener
from tests.test_binance_opening_inventory import ORDER, Venue
from tests.test_nt_trading_node_host import (
    _Artifact,
    _credential,
    _fact_spec,
    _FactCapabilityReceipt,
    _FactEmitterStub,
    _StrategyDouble,
)
from tests.test_runner_fact_production_loop import _CapturingEmitter

UID = 34567890


def manifest():
    projectors, contracts = runner_fact_capability_shape(opening_release=True)
    value = {
        "fact_kind_projectors": projectors,
        "runner_fact_contracts": contracts,
        "runtime": {
            "distribution": "oci_image",
            "image_digest": "sha256:" + "c" * 64,
            "source_revision": "d" * 40,
            "engine": "nautilus",
            "engine_version": "2.0.0rc5+sodex.3",
        },
    }
    contracts["risk"]["opening_inventory"] = binance_opening_inventory_contract(value)
    return value


@pytest.fixture
async def binance_host(tmp_path, monkeypatch, request):
    options = getattr(request, "param", {})
    monkeypatch.setattr(host_module, "LiveNode", FakeLiveNodeType)
    venue = Venue()
    for name in (
        "opening_account",
        "opening_account_config",
        "opening_orders",
        "opening_algo_orders",
        "server_time_ms",
    ):
        monkeypatch.setattr(
            BinanceVenueLedgerSource, name, lambda _self, _name=name: getattr(venue, _name)()
        )
    spec = _fact_spec("binance-opening", "binance_perpetual", trading_mode="testnet")
    spec["nautilus_config"] = {"venue": {"binance_uid": str(UID)}}
    runtime = await closed_platform_runtime(tmp_path / "runner.sqlite3", spec)
    capability = _FactCapabilityReceipt()
    capability.runner_id = runtime.verified.command.runner_id
    capability.capability_manifest = manifest()
    uids = BinanceAccountUids(opener=Opener({"uid": UID}))
    if options.get("read", True):
        await uids.require(spec, _credential())
    host = host_module.NtTradingNodeHost(
        tenant_id="tenant-a",
        runner_id=str(runtime.verified.command.runner_id),
        runner_fact_emitter=_FactEmitterStub(),
        capability_receipt=capability,
        runner_safety_boundary_factory=runtime.factory,
        venue_account_uids=uids,
    )

    class Strategy(_StrategyDouble, _GatedStrategy):
        pass

    strategy = Strategy(spec)
    strategy.submitted = []
    await host.deploy(spec, _credential(), _Artifact(strategy=strategy))
    provider = host._opening_inventory_providers[spec["deployment_instance_id"]]
    if not isinstance(provider, InventoryUnavailable):
        provider._clock_ns = provider._monotonic_ns = venue.clock
        provider._sleep = venue.sleep
    monkeypatch.setattr(
        host, "runner_fact_risk_snapshot", AsyncMock(return_value=(Decimal("1234.5"), ()))
    )
    monkeypatch.setattr(host, "get_engine_status", AsyncMock(return_value=None))
    monkeypatch.setattr(host, "deployment_ready", AsyncMock(return_value=True))
    try:
        yield SimpleNamespace(
            host=host,
            venue=venue,
            instance=spec["deployment_instance_id"],
            authority=EngineLifecycleAuthority.from_verified_command(runtime.verified),
            deployment=host.runner_fact_deployments()[0],
        )
    finally:
        await host.stop(spec["deployment_instance_id"])


def production_loop(host, **options):
    emitter = _CapturingEmitter()
    loop = RunnerFactProductionLoop(
        host=host,
        emitter=emitter,
        snapshot_interval_secs=10,
        period_secs=60,
        period_retry_secs=1,
        **options,
    )
    return loop, emitter


def equity(emission):
    return next((fact for fact in emission[1] if fact["kind"] == "equity_snapshot"), None)


async def test_the_equity_of_the_same_cycle_is_bound_to_the_flat_account(binance_host):
    loop, emitter = production_loop(binance_host.host)
    await loop._emit_observability(binance_host.deployment)
    fact = equity(emitter.emissions[0])
    inventory = fact["account_inventory"]
    assert inventory["inventory_complete"] is True
    assert inventory["scope"]["source"]["account_uid"] == UID
    assert inventory["capability_binding"]["runtime_artifact_digest"] == "c" * 64
    # The amount is the settlement cash of the capture, at the capture's own time.
    assert fact["amount"] == "1000.5"
    assert fact["observed_at"] == inventory["equity_binding"]["observed_at"]


async def test_an_open_order_keeps_the_portfolio_equity_and_an_unproven_binding(binance_host):
    binance_host.venue.states = [{"orders": [ORDER]}]
    loop, emitter = production_loop(binance_host.host)
    await loop._emit_observability(binance_host.deployment)
    fact = equity(emitter.emissions[0])
    assert fact["amount"] == "1234.5"
    assert fact["account_inventory"]["equity_binding"]["status"] == "unproven"
    assert all(fact["account_inventory"]["completeness"].values())


async def test_unreliable_clocks_leave_the_heartbeat_and_sign_no_equity(binance_host):
    binance_host.venue.skew_ms = 5_000
    loop, emitter = production_loop(binance_host.host)
    await loop._emit_observability(binance_host.deployment)
    assert [fact["kind"] for fact in emitter.emissions[0][1]] == ["heartbeat"]


@pytest.mark.parametrize("binance_host", [{"read": False}], indirect=True)
async def test_an_account_this_process_did_not_read_has_no_inventory(binance_host):
    result = await binance_host.host.read_opening_account_inventory(binance_host.authority)
    assert isinstance(result, InventoryUnavailable)
    assert result.reason == "opening_account_uid_unread"


async def test_a_venue_that_does_not_answer_in_time_keeps_the_risk_facts(binance_host, monkeypatch):
    import threading

    release = threading.Event()
    monkeypatch.setattr(host_module, "_BINANCE_OPENING_READ_SECS", 0.05)
    original = binance_host.venue.opening_account

    def slow():
        release.wait(timeout=5)
        return original()

    monkeypatch.setattr(binance_host.venue, "opening_account", slow)
    loop, emitter = production_loop(binance_host.host)
    await loop._emit_observability(binance_host.deployment)
    fact = equity(emitter.emissions[0])
    assert (fact["amount"], fact["account_inventory"]["status"]) == ("1234.5", "unavailable")
    (entry,) = binance_host.host._opening_fact_reads.values()
    release.set()
    await entry[1]
    # The late capture is not used; the next cycle takes its own.
    passes = binance_host.venue.passes
    monkeypatch.setattr(host_module, "_BINANCE_OPENING_READ_SECS", 5)
    await loop._emit_observability(binance_host.deployment)
    assert binance_host.venue.passes == passes + 2
    assert equity(emitter.emissions[1])["account_inventory"]["inventory_complete"] is True


async def test_equity_is_read_every_twenty_seconds_and_the_heartbeat_every_ten(
    binance_host, monkeypatch
):
    import asyncio

    from custos.core import runner_fact_producer

    now = [1000.0]
    monkeypatch.setattr(runner_fact_producer.time, "monotonic", lambda: now[0], raising=True)
    loop, emitter = production_loop(binance_host.host)
    stop = asyncio.Event()

    async def wait(_stop, seconds):
        now[0] += seconds
        if now[0] >= 1050:
            stop.set()

    monkeypatch.setattr(loop, "_wait", wait)
    await loop.run_observability(stop)
    assert [equity(emission) is not None for emission in emitter.emissions] == [
        True,
        False,
        True,
        False,
        True,
    ]
    assert all(
        any(fact["kind"] == "heartbeat" for fact in emission[1]) for emission in emitter.emissions
    )


async def test_a_moving_account_is_read_once_more_after_five_seconds(binance_host, monkeypatch):
    import asyncio

    from custos.core import runner_fact_producer
    from tests.test_binance_opening_inventory import account

    binance_host.venue.states = [{"account": account(usdt=str(n))} for n in range(1, 40)]
    now = [1000.0]
    waits = []
    monkeypatch.setattr(runner_fact_producer.time, "monotonic", lambda: now[0])
    loop, emitter = production_loop(binance_host.host)
    stop = asyncio.Event()

    async def wait(_stop, seconds):
        waits.append(seconds)
        now[0] += seconds
        if now[0] >= 1010:
            stop.set()

    monkeypatch.setattr(loop, "_wait", wait)
    await loop.run_observability(stop)
    assert waits == [5.0, 5.0]
    assert [equity(emission)["amount"] for emission in emitter.emissions] == ["1234.5", "1234.5"]


def test_only_the_running_image_may_be_declared_for_binance_openings():
    import copy

    from custos.core.runner_fact import _known_qualified_opening_contract

    value = manifest()
    assert _known_qualified_opening_contract(value) is True
    for change in (
        lambda m: m["runtime"].update(image_digest="sha256:" + "e" * 64),
        lambda m: m["runtime"].update(distribution="development", image_digest=None),
        lambda m: m["runner_fact_contracts"]["risk"].pop("opening_release"),
        lambda m: m["runner_fact_contracts"]["risk"]["opening_inventory"].update(
            schema_revision=True
        ),
        lambda m: m["runner_fact_contracts"]["risk"]["opening_inventory"]["complete_models"].append(
            "sodex_public_account_v1"
        ),
    ):
        changed = copy.deepcopy(value)
        change(changed)
        assert _known_qualified_opening_contract(changed) is False
