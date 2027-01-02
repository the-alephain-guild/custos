"""The host reads one Binance account for one signed deployment, and only that one."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest

pytest.importorskip("nautilus_trader")

from nautilus_trader.model import ClientOrderId

from custos.core import reduce_only
from custos.core.engine_protocol import EngineLifecycleAuthority
from custos.core.platform_process_fence import PlatformProcessRegistry
from custos.core.runner_control import ControlRefused
from custos.core.runner_fact import (
    RunnerFactContractError,
    RunnerFactEmitter,
    RunnerStateAuthorityError,
    _canonical_json_bytes,
    heartbeat,
    runner_fact_capability_shape,
)
from custos.core.runner_fact_producer import (
    CONTINUITY_TIMEOUT_SECS,
    RunnerFactEventBridge,
    RunnerFactProductionLoop,
    continue_taken_over_release,
    observe_pending_opening_release,
)
from custos.engines.nautilus import host as host_module
from custos.engines.nautilus.binance_account_uid import BinanceAccountUids
from custos.engines.nautilus.binance_ledger import BinanceVenueLedgerSource
from custos.engines.nautilus.opening_inventory import InventoryUnavailable
from custos.engines.nautilus.platform_account_identity import PlatformExecutionProcessFence
from tests._retiring_order_gate import order as venue_order
from tests.engines.nautilus.test_runner_safety_execution_boundary import _GatedStrategy, _order
from tests.fixtures.fake_live_node import FakeLiveNodeType
from tests.fixtures.platform_opening import closed_platform_runtime
from tests.test_binance_account_uid import Opener
from tests.test_binance_opening_inventory import ORDER, Venue, account
from tests.test_nt_trading_node_host import (
    _Artifact,
    _credential,
    _fact_spec,
    _FactCapabilityReceipt,
    _FactEmitterStub,
    _StrategyDouble,
)
from tests.test_runner_fact_production_loop import _CapturingEmitter
from tests.test_runner_fact_store import _runner_authority
from tests.test_runner_opening_release_command import local_release, signed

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
    return value


MANIFEST_DIGEST = hashlib.sha256(_canonical_json_bytes(manifest())).hexdigest()


async def deployed(monkeypatch, runtime, spec, uids, venue, fence=None):
    """A host of its own process: nothing but the stored state outlives another one."""

    capability = _FactCapabilityReceipt()
    capability.runner_id = runtime.verified.command.runner_id
    capability.capability_manifest = manifest()
    capability.manifest_digest = MANIFEST_DIGEST
    host = host_module.NtTradingNodeHost(
        tenant_id="tenant-a",
        runner_id=str(runtime.verified.command.runner_id),
        runner_fact_emitter=_FactEmitterStub(),
        capability_receipt=capability,
        runner_safety_boundary_factory=runtime.factory,
        venue_account_uids=uids,
        platform_process_fence=fence,
        state_store=runtime.store if fence is not None else None,
    )

    class Strategy(_StrategyDouble, _GatedStrategy):
        pass

    strategy = Strategy(spec)
    strategy.submitted = []
    # The double is no engine strategy, which is what has the name.
    monkeypatch.setattr(host_module, "registered_native_strategy_id", lambda _: "Double-000")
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
    return host


@pytest.fixture
def venue(monkeypatch):
    monkeypatch.setattr(host_module, "LiveNode", FakeLiveNodeType)
    value = Venue()
    for name in (
        "opening_account",
        "opening_account_config",
        "opening_orders",
        "opening_algo_orders",
        "server_time_ms",
    ):
        monkeypatch.setattr(
            BinanceVenueLedgerSource, name, lambda _self, _name=name: getattr(value, _name)()
        )
    return value


def binance_spec():
    spec = _fact_spec("binance-opening", "binance_perpetual", trading_mode="testnet")
    spec["nautilus_config"] = {"venue": {"binance_uid": str(UID)}}
    return spec


@pytest.fixture
async def binance_host(tmp_path, monkeypatch, request, venue):
    options = getattr(request, "param", {})
    spec = binance_spec()
    runtime = await closed_platform_runtime(tmp_path / "runner.sqlite3", spec)
    uids = BinanceAccountUids(opener=Opener({"uid": UID}))
    if options.get("read", True):
        await uids.require(spec, _credential())
    host = await deployed(monkeypatch, runtime, spec, uids, venue)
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
    from custos.core import runner_fact_producer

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


@pytest.mark.parametrize(
    ("change", "registered"),
    [
        (lambda _m: None, True),
        (lambda m: m["runtime"].update(image_digest="sha256:" + "e" * 64), False),
        (lambda m: m["runtime"].update(image_digest="c" * 64), False),
        (lambda m: m["runtime"].update(distribution="development", image_digest=None), False),
        (
            lambda m: (
                m["runtime"].update(distribution="development", image_digest=None),
                m["runner_fact_contracts"]["risk"]["opening_inventory"].update(
                    runtime_artifact_digests=["c" * 64]
                ),
            ),
            False,
        ),
    ],
)
async def test_a_binance_inventory_names_the_image_its_own_capability_declares(
    binance_host, change, registered
):
    from custos.core.opening_inventory_contract import require_opening_inventory_support

    result = await binance_host.host.read_opening_account_inventory(binance_host.authority)
    value = manifest()
    change(value)
    if registered:
        require_opening_inventory_support(result.inventory, value)
    else:
        with pytest.raises(RunnerFactContractError, match="not the runtime"):
            require_opening_inventory_support(result.inventory, value)


class ReleasedAccount:
    """One signed Binance deployment with its own registry, across host processes."""

    def __init__(self, tmp_path, monkeypatch, venue):
        self.monkeypatch, self.venue = monkeypatch, venue
        self.path = tmp_path

    async def start(self):
        self.spec = binance_spec()
        self.runtime = await closed_platform_runtime(self.path / "runner.sqlite3", self.spec)
        receipt = _FactCapabilityReceipt()
        store = self.runtime.store
        store._authority_resolver = lambda command: replace(
            _runner_authority(command),
            capability_version_id=receipt.capability_version_id,
            capability_version=receipt.capability_version,
            capability_manifest_digest=MANIFEST_DIGEST,
            strategy_id=command.command.strategy_id,
        )
        self.registry = PlatformProcessRegistry.initialize(
            self.path / "authority", host_scope_id=uuid4()
        )
        self.registry.register_store(store)
        self.fence = PlatformExecutionProcessFence(self.registry, store)
        desired = await store.load_durable_desired_command(
            self.runtime.verified.command.deployment_instance_id
        )
        self.authenticator, self.subject, self.event = local_release(desired)
        self.event["occurred_at"] = self.event["payload"]["issued_at"] = "2026-11-04T00:00:00Z"
        self.event["payload"].update(
            basis_amount="1000.5",
            currency="USDT",
            account_identity={
                "kind": "binance_account",
                "network": "testnet",
                "account_uid": UID,
            },
        )
        return self

    async def command_release(self):
        await self.runtime.store.record_opening_release(
            self.authenticator,
            subject=self.subject,
            signed_envelope=signed(self.subject, self.event),
        )

    async def host(self):
        uids = BinanceAccountUids(opener=Opener({"uid": UID}))
        await uids.require(self.spec, _credential())
        host = await deployed(
            self.monkeypatch, self.runtime, self.spec, uids, self.venue, self.fence
        )
        return host

    async def cycle(self, host):
        """One observation of the account, seven seconds after the last."""

        self.venue.now_ns += 7 * 10**9
        deployment = host.runner_fact_deployments()[0]
        bundle = await host.runner_fact_opening_bundle(
            deployment.deployment_instance_id, deployment.currency
        )
        await observe_pending_opening_release(
            deployment,
            bundle,
            host=host,
            state_store=self.runtime.store,
            authenticator=self.authenticator,
            manifest=manifest(),
        )
        lease = host._platform_process_leases[deployment.deployment_instance_id]
        return self.runtime.store.load_opening_gate_state_sync(lease.authority, lease)

    def gate(self, host):
        lease = host._platform_process_leases[self.spec["deployment_instance_id"]]
        return self.runtime.store.load_opening_gate_state_sync(lease.authority, lease)

    async def continued(self, host, **bounds):
        """The takeover's own continuation, seven seconds after the last reading."""

        self.venue.now_ns += 7 * 10**9
        return await continue_taken_over_release(
            UUID(self.spec["deployment_instance_id"]),
            host=host,
            state_store=self.runtime.store,
            manifest=manifest(),
            **{"sleep": AsyncMock(), **bounds},
        )

    def reduce_only(self):
        return self.runtime.store.load_reduce_only_sync(UUID(self.spec["deployment_instance_id"]))


@pytest.fixture
async def released_account(tmp_path, monkeypatch, venue):
    subject = await ReleasedAccount(tmp_path, monkeypatch, venue).start()
    try:
        yield subject
    finally:
        subject.registry.close()


async def test_a_release_waits_for_two_captures_and_survives_a_restart_with_a_position(
    released_account,
):
    subject = released_account
    instance = subject.spec["deployment_instance_id"]
    await subject.command_release()
    first = await subject.host()
    assert await subject.cycle(first) == "awaiting_release"
    assert await subject.cycle(first) == "released"
    await first.stop(instance)

    # The position belongs to the account, not to the process that opened it.
    subject.venue.states = [{"account": account(positions=[("BTCUSDT", "BOTH", "0.01")])}]
    second = await subject.host()
    assert second.takeover_in_progress(instance)
    # The loop that observes the account leaves the release to the takeover.
    assert await subject.cycle(second) == "awaiting_release"
    assert await subject.cycle(second) == "awaiting_release"
    assert subject.reduce_only() is None

    identity = await subject.continued(second)
    assert subject.gate(second) == "released"
    entered = subject.reduce_only()
    assert (entered.takeover_id, entered.cause, entered.generation) == (identity, "takeover", 1)
    # Released, and still nothing leaves the node until the takeover is recorded.
    assert second.takeover_in_progress(instance)
    second.enter_reduce_only(instance, identity)
    second.finish_takeover(instance)
    assert not second.takeover_in_progress(instance)
    await second.stop(instance)

    # Reduce-only is the deployment's, not the process's, and each takeover is its own.
    third = await subject.host()
    assert subject.reduce_only() == entered
    again = await subject.continued(third)
    assert again != identity
    assert subject.reduce_only().takeover_id == again
    await third.stop(instance)


async def test_a_release_that_names_another_account_is_refused_and_opens_nothing(
    released_account,
):
    subject = released_account
    named = subject.event["payload"]["account_identity"]
    named["account_uid"] = UID + 1
    with pytest.raises(RunnerStateAuthorityError, match="differs from the signed account"):
        await subject.command_release()
    host = await subject.host()
    assert await subject.cycle(host) == "awaiting_release"
    assert await subject.cycle(host) == "awaiting_release"

    # The same release for the signed account is still taken.
    named["account_uid"] = UID
    await subject.command_release()
    assert await subject.cycle(host) == "released"
    await host.stop(subject.spec["deployment_instance_id"])


async def test_a_moving_account_neither_answers_nor_refuses_its_release(released_account):
    subject = released_account
    await subject.command_release()
    host = await subject.host()
    subject.venue.states = [{"account": account(usdt=str(n))} for n in range(1, 40)]
    assert await subject.cycle(host) == "awaiting_release"
    subject.venue.states = [{}]
    assert await subject.cycle(host) == "awaiting_release"
    assert await subject.cycle(host) == "released"
    await host.stop(subject.spec["deployment_instance_id"])


async def test_a_replacement_process_must_prove_every_dimension(released_account):
    subject = released_account
    instance = subject.spec["deployment_instance_id"]
    await subject.command_release()
    first = await subject.host()
    await subject.cycle(first)
    assert await subject.cycle(first) == "released"
    await first.stop(instance)
    second = await subject.host()
    # A reading no later than the released one says nothing about the account since.
    subject.venue.now_ns -= 60 * 10**9
    with pytest.raises(RunnerStateAuthorityError):
        await subject.continued(second)
    subject.venue.now_ns += 60 * 10**9
    subject.venue.states = [{"account": account(usdt="-1")}]
    with pytest.raises(RunnerStateAuthorityError):
        await subject.continued(second)
    assert (subject.gate(second), subject.reduce_only()) == ("awaiting_release", None)
    subject.venue.states = [{}]
    await subject.continued(second)
    assert subject.gate(second) == "released"
    await second.stop(instance)


@pytest.mark.parametrize("when", ["between_nodes", "after_state_read", "older_release"])
async def test_a_hold_arriving_while_the_engine_is_being_rebuilt_closes_its_gate(
    released_account, monkeypatch, when
):
    subject = released_account
    instance = subject.spec["deployment_instance_id"]
    request, entered = uuid4(), []
    original = host_module.NtTradingNodeHost._build_runner_safety_boundary

    async def during_build(host, spec):
        if when == "between_nodes":
            host.enter_reduce_only(instance, request)
            assert host.new_exposure_refusals(instance) == ("not_running", "reduce_only")
        boundary = await original(host, spec)
        if when != "between_nodes":
            load = subject.runtime.store.load_released_generation

            async def after_state_read(identity):
                generation = await load(identity)
                host.enter_reduce_only(instance, request)
                if when == "older_release":
                    host.leave_reduce_only(instance, uuid4())
                assert "reduce_only" in host.new_exposure_refusals(instance)
                return generation

            monkeypatch.setattr(subject.runtime.store, "load_released_generation", after_state_read)
        return boundary

    monkeypatch.setattr(
        host_module.NtTradingNodeHost, "_build_runner_safety_boundary", during_build
    )
    monkeypatch.setattr(
        _GatedStrategy, "hold_new_exposure", lambda self, held: entered.append(held), raising=False
    )
    await subject.command_release()
    host = await subject.host()
    try:
        assert await subject.cycle(host) == "awaiting_release"
        assert await subject.cycle(host) == "released"
        assert host._runner_safety_boundaries[instance].reduce_only == request
        assert "reduce_only" in host.new_exposure_refusals(instance)
        assert entered and entered[-1] is True
        host.leave_reduce_only(instance, request)
        assert "reduce_only" not in host.new_exposure_refusals(instance)
    finally:
        await host.stop(instance)


async def _persist_in_first_process(database, instance):
    """Use the test runner's desired state and signing fixture in an isolated process."""
    from contextlib import asynccontextmanager
    from unittest.mock import patch

    from custos.core.deployment_controls import DeploymentControls
    from custos.core.runner_fact import RunnerFactOutbox, RunnerStateStore
    from custos.core.runtime_log_fact import RunnerRuntimeLogEmitter, RuntimeLogRedactor
    from tests.test_runner_fact_store import RUNNER_ID, _identity

    store = RunnerStateStore(
        outbox=RunnerFactOutbox(database),
        identity=_identity(),
        tenant_id="tenant-a",
        runner_id=RUNNER_ID,
        authority_resolver=_runner_authority,
    )
    verified = await store.load_durable_desired_command(instance)
    running = SimpleNamespace(verified=verified)
    capability = _FactCapabilityReceipt()

    @asynccontextmanager
    async def holding(key):
        yield key == instance

    def authority(command):
        return replace(
            _runner_authority(command),
            capability_version_id=capability.capability_version_id,
            capability_version=capability.capability_version,
            capability_manifest_digest=MANIFEST_DIGEST,
            strategy_id=command.command.strategy_id,
        )

    runtime = SimpleNamespace(
        holding=holding, running_deployment=lambda key: running if key == instance else None
    )
    node = Mock()
    node.takeover_in_progress.return_value = False
    node.withdraw_added_exposure.return_value = 0
    controls = DeploymentControls(
        runtime=runtime,
        host=node,
        store=store,
        authority_for=authority,
        compose=RunnerRuntimeLogEmitter(
            emitter=None,
            capability=SimpleNamespace(binding_status="validated"),
            redactor=RuntimeLogRedactor(),
        ).compose,
        differences=AsyncMock(return_value=()),
        restart_refusal=AsyncMock(return_value=None),
    )
    with patch.object(
        store._outbox, "_enqueue_in_transaction", side_effect=sqlite3.OperationalError("disk full")
    ):
        with pytest.raises(sqlite3.OperationalError):
            await controls.enter_reduce_only(
                {
                    "deployment_instance_id": str(instance),
                    "operator": "ops",
                    "reason": "inspect open orders",
                }
            )
    assert store.load_reduce_only_sync(instance) is None
    await controls.retry_unrecorded()
    recorded = store.load_reduce_only_sync(instance)
    assert recorded is not None and recorded.cause == "operator"
    node.withdraw_added_exposure.assert_called_once()
    print(recorded.takeover_id)


async def test_retried_hold_blocks_new_exposure_after_the_writer_process_exits(
    released_account, monkeypatch
):
    import sys

    subject = released_account
    instance = subject.spec["deployment_instance_id"]
    writer = await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        "-c",
        "import asyncio,sys; from pathlib import Path; from uuid import UUID; "
        "from tests.test_binance_opening_host import _persist_in_first_process; "
        "asyncio.run(_persist_in_first_process(Path(sys.argv[1]),UUID(sys.argv[2])))",
        str(subject.path / "runner.sqlite3"),
        instance,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        output, error = await asyncio.wait_for(writer.communicate(), 30)
    finally:
        if writer.returncode is None:
            writer.kill()
            await writer.wait()
    assert writer.returncode == 0, error.decode()[-1500:]
    identity = UUID(output.decode().strip().splitlines()[-1])
    assert not subject.runtime.boundaries
    assert subject.reduce_only().takeover_id == identity
    await subject.command_release()
    host = await subject.host()
    try:
        assert await subject.cycle(host) == "awaiting_release"
        assert await subject.cycle(host) == "released"
        assert host._runner_safety_boundaries[instance].reduce_only == identity
        assert "reduce_only" in host.new_exposure_refusals(instance)
        (strategy,) = host._active_nodes[instance].strategies
        refused = []
        monkeypatch.setattr(
            RunnerFactEventBridge,
            "record_local_refusal",
            lambda self, **fields: refused.append(fields["reason_code"]),
        )
        strategy.submit_order(venue_order("blocked", side="BUY", quantity="0.001"))
        assert refused == ["custos_runner_reduce_only"]
        assert strategy.submitted == []
        strategy.submit_order(venue_order("exit", reduce_only=True, quantity="0.001"))
        assert len(strategy.submitted) == 1
    finally:
        await host.stop(instance)


async def test_unrecorded_hold_survives_engine_replacement_before_first_release(
    released_account, monkeypatch
):
    subject = released_account
    instance = subject.spec["deployment_instance_id"]
    first = await subject.host()
    # The emergency gate closed in memory but signing the record failed.
    provisional = uuid4()
    first.enter_reduce_only(instance, provisional)
    assert subject.reduce_only() is None
    await first.stop(instance)

    told, refused = [], []
    monkeypatch.setattr(
        _GatedStrategy, "hold_new_exposure", lambda self, held: told.append(held), raising=False
    )
    monkeypatch.setattr(
        RunnerFactEventBridge,
        "record_local_refusal",
        lambda self, **fields: refused.append(fields["reason_code"]),
    )
    await subject.command_release()
    second = await subject.host()
    try:
        assert not second.takeover_in_progress(instance)
        assert await subject.cycle(second) == "awaiting_release"
        assert await subject.cycle(second) == "released"
        assert subject.reduce_only() is None
        assert "reduce_only" in second.new_exposure_refusals(instance)
        assert told and told[-1] is True
        (strategy,) = second._active_nodes[instance].strategies
        strategy.submit_order(venue_order("no-new-risk", side="BUY", quantity="0.001"))
        assert refused == ["custos_runner_reduce_only"]
        assert strategy.submitted == []
        strategy.submit_order(venue_order("exit", reduce_only=True, quantity="0.001"))
        assert len(strategy.submitted) == 1
    finally:
        await second.stop(instance)


async def test_a_run_that_could_be_taken_over_opens_under_a_release(released_account):
    host = await released_account.host()
    instance = released_account.spec["deployment_instance_id"]

    assert host._active_nodes[instance].opens_under_release
    await host.stop(instance)


def test_only_a_binance_perpetual_run_with_a_store_and_a_gate_opens_under_a_release():
    gated = SimpleNamespace(platform_opening_gate=object())
    ungated = SimpleNamespace(platform_opening_gate=None)
    perpetual = {"connector": "binance_perpetual"}
    with_store = host_module.NtTradingNodeHost(state_store=object())

    assert with_store._opens_under_release(perpetual, "live", gated)
    assert not with_store._opens_under_release({"connector": "binance"}, "live", gated)
    assert not with_store._opens_under_release({"connector": "okx_perpetual"}, "live", gated)
    assert not with_store._opens_under_release(perpetual, "live", ungated)
    assert not with_store._opens_under_release(perpetual, "live", None)
    assert not host_module.NtTradingNodeHost()._opens_under_release(perpetual, "live", gated)


async def test_nothing_leaves_the_node_until_the_takeover_is_over(released_account):
    """A cancel too: what the strategy would withdraw is the stop of the position it found."""
    subject = released_account
    instance = subject.spec["deployment_instance_id"]
    await subject.command_release()
    first = await subject.host()
    await subject.cycle(first)
    assert await subject.cycle(first) == "released"
    await first.stop(instance)

    left = []
    for name in ("cancel_order", "cancel_orders", "cancel_all_orders", "close_position"):
        subject.monkeypatch.setattr(
            _GatedStrategy, name, lambda self, *_args, _name=name, **_kwargs: left.append(_name)
        )
    refused = []
    subject.monkeypatch.setattr(
        RunnerFactEventBridge,
        "record_local_refusal",
        lambda self, **fields: refused.append(fields["reason_code"]),
    )
    second = await subject.host()
    (strategy,) = second._active_nodes[instance].strategies

    def everything():
        strategy.submit_order(_order("exit", reduce_only=True))
        strategy.modify_order(ClientOrderId("stop"))
        strategy.close_position(SimpleNamespace())
        strategy.cancel_order(ClientOrderId("stop"))
        strategy.cancel_orders([ClientOrderId("stop")])
        strategy.cancel_all_orders("BTCUSDT-PERP.BINANCE")

    everything()
    identity = await subject.continued(second)
    assert subject.gate(second) == "released"
    everything()
    assert (left, strategy.submitted) == ([], [])
    assert set(refused) == {"custos_runner_takeover_in_progress"}

    # Whoever stops it may still withdraw what could add to the position.
    second._stopping.add(instance)
    strategy.cancel_order(ClientOrderId("entry"))
    assert left == ["cancel_order"]
    second._stopping.discard(instance)

    second.enter_reduce_only(instance, identity)
    assert second.new_exposure_refusals(instance) == ("takeover_in_progress", "reduce_only")
    second.finish_takeover(instance)
    assert second.new_exposure_refusals(instance) == ("reduce_only",)
    strategy.cancel_order(ClientOrderId("stop"))
    assert left == ["cancel_order", "cancel_order"]
    await second.stop(instance)


async def test_a_node_follows_the_commands_and_a_later_one_starts_as_they_left_it(
    released_account,
):
    subject = released_account
    instance = subject.spec["deployment_instance_id"]
    host = await subject.host()
    (strategy,) = host._active_nodes[instance].strategies
    told, asked = [], []
    strategy.hold_new_exposure = told.append
    subject.monkeypatch.setattr(
        host, "_cancel_risk_increasing_orders", lambda *call: asked.append(call[::2]) or 2
    )
    assert host.new_exposure_refusals(instance) == ("opening_not_released",)

    identity = uuid4()
    host.enter_reduce_only(instance, identity)
    assert host.new_exposure_refusals(instance) == ("opening_not_released", "reduce_only")
    assert host.withdraw_added_exposure(instance, "reduce_only_requested") == 2
    assert asked == [(instance, "reduce_only_requested")]
    # An order that was never answered is settled meanwhile. The strategy still must not take
    # its stop down for an order the gate refuses.
    boundary = host._runner_safety_boundaries[instance]
    boundary.hold_new_exposure(True)
    boundary.hold_new_exposure(False)
    host._tell_strategy_of_hold(boundary, strategy, False)
    host.leave_reduce_only(instance, uuid4())
    host.leave_reduce_only(instance, identity)
    assert told == [True, True, True, False]
    await host.stop(instance)

    # With no node there is nothing to tell; the store says it to the next one.
    host.enter_reduce_only(instance, identity)
    host.leave_reduce_only(instance, identity)
    assert host.withdraw_added_exposure(instance, "reduce_only_requested") is None
    with subject.runtime.store._outbox.scoped_connection(write=True) as connection:
        reduce_only.enter(connection, UUID(instance), 1, identity, "operator")
    later = await subject.host()
    assert "reduce_only" in later.new_exposure_refusals(instance)
    await later.stop(instance)


class _Refused(Exception):
    def __init__(self, code):
        super().__init__(f"{code}: told")
        self.code = code


async def test_the_strategys_drawdown_stop_is_shown_and_ended_by_the_strategy(released_account):
    subject = released_account
    instance = subject.spec["deployment_instance_id"]
    host = await subject.host()
    (strategy,) = host._active_nodes[instance].strategies
    assert host.drawdown_stop(instance) is None
    who = {"operator": "ops", "reason": "looked"}
    with pytest.raises(ControlRefused) as nothing:
        host.reset_drawdown_peak(instance, **who)
    assert nothing.value.code == "not_stopped"

    stop = SimpleNamespace(
        reason="max_drawdown", at_ns=1_766_550_400 * 10**9, peak_equity=Decimal(1000), equity=895
    )
    strategy.drawdown_stop = stop
    assert host.drawdown_stop(instance) == {
        "stopped_at": "2025-12-24T04:26:40Z",
        "reason": "max_drawdown",
        "peak_equity": "1000",
        "equity": "895",
    }
    assert host.new_exposure_refusals(instance)[-1] == "drawdown_reached"
    asked = []

    def ended(**by):
        asked.append(by)
        strategy.drawdown_stop = None
        return SimpleNamespace(
            peak_before=Decimal(1000), equity=Decimal("890.5"), waits_for_next_day=True
        )

    for error, raised in ((_Refused("equity_unreliable"), ControlRefused), (OSError(), OSError)):
        strategy.reset_drawdown_peak = Mock(side_effect=error)
        with pytest.raises(raised) as refused:
            host.reset_drawdown_peak(instance, **who)
    strategy.reset_drawdown_peak = Mock(side_effect=_Refused("equity_unreliable"))
    with pytest.raises(ControlRefused) as refused:
        host.reset_drawdown_peak(instance, **who)
    assert refused.value.code == "strategy_equity_unreliable"
    strategy.reset_drawdown_peak = ended
    assert host.reset_drawdown_peak(instance, **who) == {
        "peak_before": "1000",
        "equity": "890.5",
        "waits_for_next_day": True,
    }
    assert asked == [who]
    # A sentence about the file is for the log of the strategy, not for a signed field.
    stop.reason = "risk state unreadable: /arx/state/x is gone"
    strategy.drawdown_stop = stop
    assert host.drawdown_stop(instance)["reason"] == "risk_state_unusable"
    await host.stop(instance)
    assert host.drawdown_stop(instance) is None


async def test_a_start_after_one_that_kept_its_risk_state_is_told_so(released_account):
    subject = released_account
    instance = subject.spec["deployment_instance_id"]
    told, asked = [], []
    for name in ("declare_run_environment", "declare_checkpoint_directory"):
        subject.monkeypatch.setattr(
            _StrategyDouble, name, lambda _self, *_said: None, raising=False
        )
    for name in ("require_kept_risk_state", "declare_earlier_run"):
        subject.monkeypatch.setattr(
            _StrategyDouble, name, lambda _self, _name=name: told.append(_name), raising=False
        )
    subject.monkeypatch.setattr(
        _StrategyDouble,
        "declare_entry_admission",
        lambda _self, ask: asked.append(ask),
        raising=False,
    )
    store = subject.runtime.store
    first = await subject.host()
    required = "require_kept_risk_state"
    assert (told, store.risk_state_was_kept_sync(UUID(instance))) == ([required], False)
    assert asked[0]() == ("opening_not_released",)
    runtime, authority = first._active_nodes[instance], first._lifecycle_authorities[instance]
    first._remember_kept_risk_state(authority, runtime)
    assert not store.risk_state_was_kept_sync(UUID(instance)), "this toolkit keeps none"
    runtime.strategies[0].risk_state_kept = True
    first._remember_kept_risk_state(authority, runtime)
    await first.stop(instance)
    assert asked[0]() == ()

    second = await subject.host()
    assert told == [required, required, "declare_earlier_run"]
    await second.stop(instance)


async def test_what_keeps_a_node_from_adding_is_on_the_signed_log(released_account):
    subject = released_account
    instance = subject.spec["deployment_instance_id"]
    signed = []
    log = SimpleNamespace(emit_sync=lambda authority, **report: signed.append((authority, report)))
    subject.monkeypatch.setattr(host_module, "_STANDING_REPORT_INTERVAL_SECS", 0.001)
    subject.monkeypatch.setattr(host_module.NtTradingNodeHost, "_runtime_log", lambda _self: log)
    host = await subject.host()
    host._active_nodes[instance].seen.ready = True
    await asyncio.sleep(0.02)
    assert signed == [], "a deployment that waits for its release is held by nothing"
    boundary = host._runner_safety_boundaries[instance]
    boundary.hold_new_exposure(True)
    await asyncio.sleep(0.02)
    boundary.hold_new_exposure(False)
    await asyncio.sleep(0.02)
    held, resumed = signed
    authority = host._runner_fact_contexts[instance][0].authority
    assert held[0] == resumed[0] == authority
    assert (held[1]["component"], held[1]["message"]) == (
        "custos.new_exposure",
        "new_exposure_held",
    )
    assert resumed[1]["message"] == "new_exposure_resumed"
    assert held[1]["correlation_id"] == authority.deployment_instance_id
    await host.stop(instance)


async def test_the_engines_positions_are_read_with_their_sign_and_name(released_account):
    host = await released_account.host()
    instance = released_account.spec["deployment_instance_id"]
    cache = host._active_nodes[instance].cache

    def position(name, quantity, is_long):
        return SimpleNamespace(
            id=name, instrument_id="BTCUSDT-PERP.BINANCE", quantity=quantity, is_long=is_long
        )

    cache.positions[:] = [position("P-1", "0.030", True), position("P-2", "0.010", False)]
    assert host.engine_positions(instance) == (
        ("P-1", "BTCUSDT-PERP.BINANCE", Decimal("0.030")),
        ("P-2", "BTCUSDT-PERP.BINANCE", Decimal("-0.010")),
    )
    cache.positions.clear()
    await host.stop(instance)


async def test_the_permission_and_reduce_only_are_one_commit(released_account, monkeypatch):
    subject = released_account
    instance = subject.spec["deployment_instance_id"]
    await subject.command_release()
    first = await subject.host()
    await subject.cycle(first)
    assert await subject.cycle(first) == "released"
    await first.stop(instance)
    second = await subject.host()

    enter = reduce_only.enter
    monkeypatch.setattr(reduce_only, "enter", Mock(side_effect=sqlite3.OperationalError("full")))
    with pytest.raises(sqlite3.OperationalError):
        await subject.continued(second)
    # Never the permission alone: it would let this node add to the position it found.
    assert (subject.gate(second), subject.reduce_only()) == ("awaiting_release", None)
    monkeypatch.setattr(reduce_only, "enter", enter)
    await subject.continued(second)
    assert subject.gate(second) == "released"
    assert subject.reduce_only() is not None
    await second.stop(instance)


async def test_an_account_that_keeps_moving_ends_the_takeover_in_time(released_account):
    subject = released_account
    instance = subject.spec["deployment_instance_id"]
    await subject.command_release()
    first = await subject.host()
    await subject.cycle(first)
    assert await subject.cycle(first) == "released"
    await first.stop(instance)
    second = await subject.host()
    # It settles after a few readings: those before it are neither an answer nor a refusal.
    # Each reading of the account holds up to several passes.
    subject.venue.passes = 0
    subject.venue.states = [{"account": account(usdt=str(n))} for n in range(1, 40)]
    waits = []

    async def wait(seconds):
        waits.append(seconds)
        if len(waits) == 3:
            subject.venue.states = [{}]

    await subject.continued(second, sleep=wait)
    assert waits == [5.0, 15.0, 15.0]
    assert CONTINUITY_TIMEOUT_SECS == 60
    assert subject.gate(second) == "released"
    await second.stop(instance)

    third = await subject.host()
    subject.venue.passes = 0
    subject.venue.states = [{"account": account(usdt=str(n))} for n in range(1, 10_000)]
    with pytest.raises(TimeoutError):
        await subject.continued(third, timeout_secs=0.5, sleep=lambda _: asyncio.sleep(0.05))
    assert subject.gate(third) == "awaiting_release"
    await third.stop(instance)


async def test_the_first_equity_precedes_the_start_and_everything_held_behind_it(
    released_account,
):
    subject = released_account
    outbox, store, verified = (
        subject.runtime.outbox,
        subject.runtime.store,
        subject.runtime.verified,
    )
    host = await subject.host()
    instance = subject.spec["deployment_instance_id"]
    authority = host.runner_fact_deployments()[0].authority
    store.hold_start_facts(verified)
    emitter = RunnerFactEmitter(outbox, store._identity, lambda: None)
    assert emitter.awaits_start(authority)
    early = heartbeat(event_id=uuid4(), status="online", observed_at="2026-12-24T01:00:00Z")
    assert await emitter.emit(authority, [early]) is None
    assert await outbox.pending() == []

    # The loop leaves an instance alone until its start is recorded.
    loop, captured = production_loop(host)
    captured.awaits_start = emitter.awaits_start
    stop = asyncio.Event()

    async def end(_stop, _seconds):
        stop.set()

    loop._wait = end
    await loop.run_observability(stop)
    assert captured.emissions == []

    lifecycle = host._lifecycle_authorities[instance]
    assert host.requires_start_equity(subject.spec)
    with pytest.raises(Exception, match="requires its own first equity"):
        await commit_start(store, verified, None)
    assert await outbox.pending() == [] and emitter.awaits_start(authority)

    await commit_start(store, verified, await host.observe_start_equity(lifecycle))
    batches = [json.loads(row.payload) for row in await outbox.pending()]
    assert [[fact["kind"] for fact in batch["facts"]] for batch in batches] == [
        ["equity_snapshot", "position_snapshot"],
        ["RunnerDeploymentLifecycleFact.v1"],
        ["heartbeat"],
    ]
    assert [batch["source_seq_start"] for batch in batches] == [1, 3, 4]
    assert batches[2]["facts"][0]["event_id"] == str(early["event_id"])
    assert not emitter.awaits_start(authority)
    await host.stop(instance)


async def commit_start(store, verified, start_equity):
    return await store.commit_applied_and_enqueue_lifecycle(
        delivery_id="start",
        verified=verified,
        engine_handle="engine",
        observed_status="ready",
        start_equity=start_equity,
    )


async def test_a_refused_start_is_said_before_what_was_held_and_carries_no_equity(
    released_account,
):
    subject = released_account
    outbox, store, verified = (
        subject.runtime.outbox,
        subject.runtime.store,
        subject.runtime.verified,
    )
    store.hold_start_facts(verified)
    emitter = RunnerFactEmitter(outbox, store._identity, lambda: None)
    authority = store._authority_resolver(verified)
    held = heartbeat(event_id=uuid4(), status="degraded", observed_at="2026-12-24T01:00:00Z")
    await emitter.emit(authority, [held])
    await store.commit_verified_command_outcome_and_enqueue_fact(
        delivery_id="start",
        verified=verified,
        outcome="retry_exhausted",
        reason_code="engine_start_failed",
        engine_handle=None,
        observed_status="quarantined",
        lifecycle_state="stopped",
    )
    kinds = [
        fact["kind"] for row in await outbox.pending() for fact in json.loads(row.payload)["facts"]
    ]
    assert kinds == ["RunnerDeploymentLifecycleFact.v1", "heartbeat"]


async def test_a_capture_after_the_emission_time_is_never_signed(released_account, monkeypatch):
    from custos.core import runner_fact

    subject = released_account
    store, verified = subject.runtime.store, subject.runtime.verified
    host = await subject.host()
    instance = subject.spec["deployment_instance_id"]
    store.hold_start_facts(verified)
    equity_now = await host.observe_start_equity(host._lifecycle_authorities[instance])
    monkeypatch.setattr(runner_fact, "_utc_now", lambda: "2026-12-24T01:00:00Z")
    with pytest.raises(Exception, match="follows the batch emission"):
        await commit_start(store, verified, equity_now)
    assert await subject.runtime.outbox.pending() == []
    await host.stop(instance)


@pytest.mark.parametrize(
    ("basis", "balance"), [("0", "0"), ("0.00000001", "0"), ("0", "0.00000001")]
)
async def test_an_empty_wallet_or_zero_allocation_never_opens_the_gate(
    released_account, basis, balance
):
    subject = released_account
    subject.event["payload"]["basis_amount"] = basis
    subject.venue.states = [{"account": account(usdt=balance)}]
    await subject.command_release()
    first = await subject.host()
    try:
        assert await subject.cycle(first) == "awaiting_release"
        assert await subject.cycle(first) != "released"
        import json

        with subject.runtime.store._outbox._connect() as db:
            state, signed_batch = db.execute(
                "SELECT state,signed_fact_batch FROM runner_opening_release_inbox"
            ).fetchone()
        assert state == "refused"
        assert json.loads(signed_batch)["facts"][0]["reason"] == "balance_mismatch"
    finally:
        await first.stop(subject.spec["deployment_instance_id"])


async def test_a_missing_release_check_does_not_waive_the_second_capture(
    released_account, monkeypatch
):
    subject = released_account
    await subject.command_release()
    first = await subject.host()
    try:
        monkeypatch.setattr(first, "runner_fact_opening_release_ready", None)
        assert await subject.cycle(first) == "awaiting_release"
    finally:
        await first.stop(subject.spec["deployment_instance_id"])
