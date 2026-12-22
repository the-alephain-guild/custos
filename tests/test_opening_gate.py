from __future__ import annotations

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event
from types import SimpleNamespace

import pytest

from custos.cli._daemon import _build_runner_safety_boundary_factory
from custos.core.engine_protocol import EngineLifecycleAuthority
from tests.cli.test_runner_safety_daemon_composition import _Resolver
from tests.test_runner_fact_store import _runner_fact_store, _verified_command


async def test_signed_running_command_persists_a_closed_opening_gate_across_reopen(tmp_path):
    database = tmp_path / "runner.sqlite3"
    _, store = _runner_fact_store(database)
    _, _, verified = _verified_command()
    await store.record_desired_command(
        command=verified.command,
        command_fingerprint=verified.command_fingerprint,
        verification_receipt=verified.verification_receipt,
    )
    authority = EngineLifecycleAuthority.from_verified_command(verified)

    assert store.load_opening_gate_state_sync(authority) == "awaiting_release"

    _, restarted = _runner_fact_store(database)
    assert restarted.load_opening_gate_state_sync(authority) == "awaiting_release"


async def test_signed_boundary_refuses_a_reduce_only_submit_before_reserving(tmp_path):
    from custos.engines.nautilus.runner_safety import RunnerSafetyOrderGate
    from tests.engines.nautilus.test_runner_safety_execution_boundary import _Semantics

    _, store = _runner_fact_store(tmp_path / "runner.sqlite3")
    _, _, verified = _verified_command()
    await store.record_desired_command(
        command=verified.command,
        command_fingerprint=verified.command_fingerprint,
        verification_receipt=verified.verification_receipt,
    )
    boundary = await _build_runner_safety_boundary_factory(
        state_store=store, safety_policy_resolver=_Resolver()
    )(verified.command.to_runtime_spec().model_dump(mode="python"))
    boundary.bind_runtime(semantics=_Semantics())
    sent, refusals = [], []
    gate = RunnerSafetyOrderGate(
        boundary=boundary, client_order_id_len_limit=None, on_refusal=refusals.append
    )
    order = SimpleNamespace(
        client_order_id="opening-order-1",
        instrument_id="BTCUSDT-PERP.BINANCE",
        side="BUY",
        reduce_only=True,
        quantity="1",
        notional="10",
        emulation_trigger=None,
        exec_algorithm_id=None,
    )

    assert gate.submit_order(sent.append, order) is False
    assert sent == []
    assert [fact.reason_code for fact in refusals] == ["awaiting_opening_release"]


def test_signed_host_cannot_install_an_ungated_strategy():
    from custos.engines.nautilus.host import NtTradingNodeHost
    from tests.engines.nautilus.test_runner_safety_host_wiring import _Strategy

    host, strategy = NtTradingNodeHost(), _Strategy()
    with pytest.raises(RuntimeError, match="platform opening gate"):
        host._attach_runtime_bridges(
            "instance-1", strategy, object(), (SimpleNamespace(), None), None
        )


@pytest.fixture
async def runtime(tmp_path):
    pytest.importorskip("nautilus_trader")
    from custos.engines.nautilus.runner_safety import RunnerSafetyOrderGate
    from tests.engines.nautilus.test_runner_safety_execution_boundary import _Semantics

    database = tmp_path / "runner.sqlite3"
    outbox, store = _runner_fact_store(database)
    _, _, verified = _verified_command()
    await store.record_desired_command(
        command=verified.command,
        command_fingerprint=verified.command_fingerprint,
        verification_receipt=verified.verification_receipt,
    )
    spec = verified.command.to_runtime_spec().model_dump(mode="python")
    boundary = await _build_runner_safety_boundary_factory(
        state_store=store, safety_policy_resolver=_Resolver()
    )(spec)
    boundary.bind_runtime(semantics=_Semantics())
    refusals = []
    gate = RunnerSafetyOrderGate(
        boundary=boundary, client_order_id_len_limit=None, on_refusal=refusals.append
    )
    return SimpleNamespace(
        database=database,
        outbox=outbox,
        store=store,
        verified=verified,
        spec=spec,
        boundary=boundary,
        gate=gate,
        refusals=refusals,
    )


@pytest.mark.parametrize(
    ("method", "arguments", "keywords"),
    [
        ("submit_order", (SimpleNamespace(client_order_id="entry"),), {}),
        ("submit_order_list", (SimpleNamespace(orders=()),), {}),
        ("modify_order", ("resting-order",), {}),
        ("modify_orders", ([],), {}),
        ("market_exit", (), {}),
        ("close_position", (object(),), {"reduce_only": True}),
        ("close_position", (object(),), {"reduce_only": None}),
        ("close_all_positions", ("BTCUSDT-PERP.BINANCE",), {}),
        ("close_all_positions", ("BTCUSDT-PERP.BINANCE",), {"reduce_only": None}),
    ],
)
async def test_every_order_creating_operation_is_stopped_before_native_dispatch(
    runtime, method, arguments, keywords
):
    sent = []
    getattr(runtime.gate, method)(
        lambda *_args, **_kwargs: sent.append(True), *arguments, **keywords
    )
    assert sent == []
    assert [fact.reason_code for fact in runtime.refusals] == ["awaiting_opening_release"]


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM runner_opening_gate",
        "DELETE FROM desired_deployments",
        "UPDATE runner_opening_gate SET generation = generation + 1",
        "UPDATE runner_opening_gate SET deployment_spec_digest = 'bad'",
        "UPDATE runner_opening_gate SET command_fingerprint = 'bad'",
        "UPDATE runner_opening_gate SET state = 'released'",
        "UPDATE desired_deployments SET canonical_command = '{bad'",
        "DROP TABLE runner_opening_gate",
    ],
)
async def test_missing_corrupt_or_foreign_gate_never_falls_back_to_offline(runtime, statement):
    with sqlite3.connect(runtime.database) as connection:
        connection.execute("PRAGMA ignore_check_constraints = ON")
        connection.execute(statement)
    sent = []
    runtime.gate.close_position(lambda *_args, **_kwargs: sent.append(True), object())
    assert sent == []
    assert len(runtime.refusals) == 1
    assert runtime.refusals[0].reason_code == "custos_runtime_control_unavailable"


@pytest.mark.parametrize("lifecycle", ["paused", "stopped", "archived"])
async def test_new_non_running_desired_command_retires_the_old_gate(runtime, lifecycle):
    def change(event):
        event["aggregate_version"] = 2
        event["payload"]["generation"] = 2
        event["payload"]["lifecycle_state"] = lifecycle

    _, _, next_command = _verified_command(mutate_event=change)
    await runtime.store.record_desired_command(
        command=next_command.command,
        command_fingerprint=next_command.command_fingerprint,
        verification_receipt=next_command.verification_receipt,
    )
    assert (
        runtime.store.load_opening_gate_state_sync(
            EngineLifecycleAuthority.from_verified_command(next_command)
        )
        == "revoked"
    )
    sent = []
    runtime.gate.close_position(lambda *_args, **_kwargs: sent.append(True), object())
    runtime.gate.cancel(lambda *_args, **_kwargs: sent.append(True), "old-order")
    assert sent == []
    assert len(runtime.refusals) == 2


async def test_closed_gate_allows_cancellation_for_its_current_signed_authority(runtime):
    sent = []
    runtime.gate.cancel(sent.append, "leftover-order")
    assert sent == ["leftover-order"]
    assert runtime.refusals == []


async def test_native_delivery_binds_the_real_durable_control_factory_without_opening(runtime):
    from custos.core.order_reservation_boundary import ExecutionControlUnavailable
    from custos.engines.nautilus.runner_safety import install_order_gate
    from tests.engines.nautilus.test_runner_safety_execution_boundary import _GatedStrategy, _order

    class DeliveryAware(_GatedStrategy):
        def _bind_control_delivery(self, context_factory):
            self.context_factory = context_factory

    strategy = DeliveryAware()
    install_order_gate(strategy, runtime.gate)
    assert strategy.context_factory.__self__ is runtime.boundary
    with strategy.context_factory():
        with sqlite3.connect(runtime.database, timeout=0) as other:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("BEGIN IMMEDIATE")
    with sqlite3.connect(runtime.database, timeout=0) as other:
        other.execute("BEGIN IMMEDIATE")
        other.rollback()
    assert strategy.submit_order(_order("still-closed")) is False
    assert strategy.submitted == []
    assert [refusal.reason_code for refusal in runtime.refusals] == ["awaiting_opening_release"]

    def pause(event):
        event["aggregate_version"] = 2
        event["payload"]["generation"] = 2
        event["payload"]["lifecycle_state"] = "paused"

    _, _, changed = _verified_command(mutate_event=pause)
    await runtime.store.record_desired_command(
        command=changed.command,
        command_fingerprint=changed.command_fingerprint,
        verification_receipt=changed.verification_receipt,
    )
    with pytest.raises(ExecutionControlUnavailable):
        with strategy.context_factory():
            pytest.fail("the original native context admitted a retired signed authority")


@pytest.mark.parametrize("binding", ["not-callable", "raises"])
async def test_native_delivery_binding_failure_precedes_hook_installation(runtime, binding):
    from custos.engines.nautilus.runner_safety import install_order_gate
    from custos.engines.nautilus.strategy_hooks import StrategyHookUnsupported
    from tests.engines.nautilus.test_runner_safety_execution_boundary import _GatedStrategy

    class DeliveryAware(_GatedStrategy):
        def _bind_control_delivery(self, _context_factory):
            raise RuntimeError("native owner is unavailable")

    strategy = DeliveryAware()
    if binding == "not-callable":
        strategy._bind_control_delivery = object()
    expected = StrategyHookUnsupported if binding == "not-callable" else RuntimeError
    with pytest.raises(expected):
        install_order_gate(strategy, runtime.gate)
    assert "submit_order" not in vars(strategy)
    assert "cancel_order" not in vars(strategy)


async def test_strategy_config_cannot_forge_a_release_or_select_an_unsigned_lane(runtime):
    from custos.engines.nautilus.runner_safety import install_order_gate
    from tests.engines.nautilus.test_runner_safety_execution_boundary import _GatedStrategy, _order

    strategy = _GatedStrategy()
    strategy.config = SimpleNamespace(
        manage_contingent_orders=False,
        manage_gtd_expiry=False,
        manage_stop=False,
        opening_gate="released",
        opening_release=True,
        offline=True,
    )
    install_order_gate(strategy, runtime.gate)
    assert strategy.submit_order(_order("external-signal", reduce_only=True)) is False
    assert strategy.submitted == []


async def test_a_refusal_can_write_the_shared_fact_outbox_without_a_control_lock(runtime):
    from custos.engines.nautilus.runner_safety import RunnerSafetyOrderGate
    from tests.test_runner_fact_store import _fact, _identity, _runner_authority

    authority = _runner_authority(runtime.verified)
    gate = RunnerSafetyOrderGate(
        boundary=runtime.boundary,
        client_order_id_len_limit=None,
        on_refusal=lambda _refusal: runtime.outbox.enqueue_sync(
            authority, _identity(), (_fact("refused"),)
        ),
    )
    gate.close_position(lambda *_args: pytest.fail("native close reached"), object())
    assert len(await runtime.outbox.pending()) == 1


async def test_installed_native_strategy_cannot_submit_from_on_start(runtime, tmp_path):
    import gc

    from nautilus_trader.backtest import BacktestEngine
    from nautilus_trader.config import BacktestEngineConfig, LoggerConfig
    from nautilus_trader.model import AccountType, AggressorSide, Money, OmsType, OrderSide

    from custos.engines.nautilus.runner_safety import install_order_gate
    from tests.fixtures import nt_data_stubs
    from tests.test_client_order_id_sandbox_execution import (
        _INSTRUMENT,
        _VENUE,
        USDT,
        _strategy_config,
        _SubmitsOneOrder,
    )

    class AttemptsFromStart(_SubmitsOneOrder):
        def on_start(self):
            self.submit_order(
                self.order_factory.market(
                    instrument_id=_INSTRUMENT.id,
                    order_side=OrderSide.BUY,
                    quantity=_INSTRUMENT.make_qty(1),
                )
            )
            self.submit_order_list(object())
            self.modify_order("unregistered-order")
            self.modify_orders([])
            self.close_position(object(), reduce_only=None)
            self.close_all_positions(_INSTRUMENT.id)
            self.market_exit()

    engine = BacktestEngine(config=BacktestEngineConfig(logging=LoggerConfig(bypass_logging=True)))
    engine.add_venue(
        venue=_VENUE,
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=USDT,
        starting_balances=[Money(1_000_000, USDT)],
    )
    engine.add_instrument(_INSTRUMENT)
    strategy = AttemptsFromStart(_strategy_config(tmp_path))
    install_order_gate(strategy, runtime.gate)
    engine.add_strategy(strategy)
    engine.add_data(
        [
            nt_data_stubs.quote_tick(
                _INSTRUMENT,
                bid_price=100.0,
                ask_price=100.0,
                ts_event=1_000_000_000,
                ts_init=1_000_000_000,
            ),
            nt_data_stubs.trade_tick(
                _INSTRUMENT,
                price=100.0,
                size=1.0,
                aggressor_side=AggressorSide.BUY,
                ts_event=1_000_000_000,
                ts_init=1_000_000_000,
            ),
        ]
    )
    try:
        engine.run()
        assert strategy.filled_client_order_id is None
        assert engine.cache.orders() == []
        assert [item.reason_code for item in runtime.refusals] == ["awaiting_opening_release"] * 7
    finally:
        engine.dispose()
        # Native strategies are thread-affine. Collect hook cycles here rather
        # than letting a later concurrency fixture collect them on its worker.
        del strategy, engine
        gc.collect()


async def test_missing_gate_on_an_old_database_is_not_repaired_into_permission(runtime):
    from custos.core.runner_fact import RunnerStateDurabilityError

    with sqlite3.connect(runtime.database) as connection:
        connection.execute("DELETE FROM runner_opening_gate")
    _, restarted = _runner_fact_store(runtime.database)
    await restarted.record_desired_command(
        command=runtime.verified.command,
        command_fingerprint=runtime.verified.command_fingerprint,
        verification_receipt=runtime.verified.verification_receipt,
    )
    with pytest.raises(RunnerStateDurabilityError, match="missing"):
        restarted.load_opening_gate_state_sync(
            EngineLifecycleAuthority.from_verified_command(runtime.verified)
        )


async def test_gate_creation_failure_rolls_back_the_new_signed_desired_command(tmp_path):
    database = tmp_path / "runner.sqlite3"
    _, store = _runner_fact_store(database)
    with sqlite3.connect(database) as connection:
        connection.executescript("""
            CREATE TRIGGER deny_gate BEFORE INSERT ON runner_opening_gate
            BEGIN SELECT RAISE(ABORT, 'fixture gate write failed'); END;
        """)
    _, _, verified = _verified_command()
    with pytest.raises(sqlite3.IntegrityError, match="gate write failed"):
        await store.record_desired_command(
            command=verified.command,
            command_fingerprint=verified.command_fingerprint,
            verification_receipt=verified.verification_receipt,
        )
    assert await store.list_recoverable_desired_command_identities() == ()


@pytest.mark.parametrize("lifecycle", ["paused", "stopped"])
async def test_desired_retirement_waits_for_current_cancellation_then_fences_it(runtime, lifecycle):
    def change(event):
        event["aggregate_version"] = 2
        event["payload"]["generation"] = 2
        event["payload"]["lifecycle_state"] = lifecycle

    _, _, newer = _verified_command(mutate_event=change)
    entered = Event()

    def retire():
        entered.set()
        asyncio.run(
            runtime.store.record_desired_command(
                command=newer.command,
                command_fingerprint=newer.command_fingerprint,
                verification_receipt=newer.verification_receipt,
            )
        )

    with ThreadPoolExecutor(max_workers=1) as executor:
        with runtime.boundary.dispatch_control():
            pending = executor.submit(retire)
            assert entered.wait(timeout=2)
            assert not pending.done()
        pending.result(timeout=2)
    cancelled = []
    runtime.gate.cancel(cancelled.append, "old-generation-order")
    assert cancelled == []


async def test_recovery_factory_and_forged_strategy_configuration_stay_closed(runtime):
    from custos.engines.nautilus.runner_safety import RunnerSafetyOrderGate

    _, restarted = _runner_fact_store(runtime.database)
    durable = await restarted.load_durable_desired_command(
        runtime.verified.command.deployment_instance_id
    )
    assert durable.command.generation == runtime.verified.command.generation
    spec = runtime.verified.command.to_runtime_spec().model_dump(mode="python")
    spec["offline"] = True
    spec["opening_release"] = {"outcome": "acknowledged"}
    boundary = await _build_runner_safety_boundary_factory(
        state_store=restarted, safety_policy_resolver=_Resolver()
    )(spec)
    refusals, sent = [], []
    gate = RunnerSafetyOrderGate(
        boundary=boundary, client_order_id_len_limit=None, on_refusal=refusals.append
    )
    gate.close_all_positions(lambda *_args: sent.append(True), "BTCUSDT-PERP.BINANCE")
    assert sent == []
    assert [item.reason_code for item in refusals] == ["awaiting_opening_release"]


async def test_actual_command_runtime_recovery_keeps_its_execution_boundary_closed(runtime):
    from custos.core.runner_command_intake import CommandDeliveryPolicy
    from custos.core.runner_command_runtime import RunnerCommandRuntimeCoordinator
    from custos.engines.nautilus.runner_safety import RunnerSafetyOrderGate
    from tests.test_engine_recovery_persistence import supervisor
    from tests.test_runner_command_runtime import _CredentialResolver, _Intake
    from tests.test_runner_command_runtime_failure_modes import (
        _ActivatingArtifactRuntime,
        _RecordingResolver,
        _SandboxEngine,
    )

    _, restarted = _runner_fact_store(runtime.database)
    sent, refusals, events = [], [], []

    class OpeningAttemptingEngine(_SandboxEngine):
        async def deploy(self, spec, credential, artifact):
            boundary = await _build_runner_safety_boundary_factory(
                state_store=restarted, safety_policy_resolver=_Resolver()
            )(spec)
            gate = RunnerSafetyOrderGate(
                boundary=boundary, client_order_id_len_limit=None, on_refusal=refusals.append
            )
            gate.close_position(lambda *_args: sent.append(True), object())
            return await self._engine.deploy(spec, credential, artifact)

    engine = OpeningAttemptingEngine()
    coordinator = RunnerCommandRuntimeCoordinator(
        intake=_Intake(verified=runtime.verified),
        durability=restarted,
        release_resolver=_RecordingResolver(events),
        artifact_runtime=_ActivatingArtifactRuntime(events, restarted, runtime.verified),
        entry_point_loader=object(),
        credential_resolver=_CredentialResolver(),
        engine_lifecycle=supervisor(restarted, engine),
        delivery_policy=CommandDeliveryPolicy(in_progress_interval_seconds=0.01),
        capability_binding=lambda _verified: None,
    )
    try:
        ready = await coordinator.recover(runtime.verified)
        assert ready is not None
        assert sent == []
        assert [item.reason_code for item in refusals] == ["awaiting_opening_release"]
        assert (
            restarted.load_opening_gate_state_sync(
                EngineLifecycleAuthority.from_verified_command(runtime.verified)
            )
            == "awaiting_release"
        )
    finally:
        await coordinator._cancel_engine_supervision(
            runtime.verified.command.deployment_instance_id
        )


@pytest.mark.parametrize("component", ["emitter", "capability", "factory"])
def test_partial_signed_composition_cannot_silently_become_an_offline_host(component):
    pytest.importorskip("nautilus_trader")
    from custos.engines.nautilus.host import NtTradingNodeHost
    from tests.engines.nautilus.test_runner_safety_host_wiring import _Strategy

    components = {
        "emitter": {"runner_fact_emitter": object()},
        "capability": {"capability_receipt": object()},
        "factory": {"runner_safety_boundary_factory": lambda _spec: None},
    }
    host, strategy = NtTradingNodeHost(**components[component]), _Strategy()
    with pytest.raises(RuntimeError, match="platform opening gate"):
        host._attach_runtime_bridges("instance-1", strategy, object(), None, None)
    assert "submit_order" not in vars(strategy)


async def test_host_installs_a_persisted_gate_before_add_strategy_and_run(runtime, monkeypatch):
    import gc

    from custos.core.runner_fact import RunnerFactEmitter
    from custos.engines.nautilus import host as host_module
    from tests.engines.nautilus.test_runner_safety_execution_boundary import _GatedStrategy, _order
    from tests.fixtures.fake_live_node import FakeBuilder, FakeLiveNode, FakeLiveNodeType
    from tests.fixtures.toolkit_identity import release_artifact, running
    from tests.test_nt_trading_node_host import (
        _credential,
        _FactCapabilityReceipt,
        _StrategyDouble,
    )
    from tests.test_runner_fact_store import _identity

    class Strategy(_StrategyDouble, _GatedStrategy):
        def __init__(self, spec):
            _StrategyDouble.__init__(self, spec)
            self.submitted = []

    authority = EngineLifecycleAuthority.from_verified_command(runtime.verified)
    stages = []
    original_add, original_run = FakeLiveNode.add_strategy, FakeLiveNode.run_async

    def add(node, strategy):
        stages.append("add")
        assert runtime.store.load_opening_gate_state_sync(authority) == "awaiting_release"
        assert strategy.submit_order(_order("before-native-start", reduce_only=True)) is False
        assert strategy.submitted == []
        original_add(node, strategy)

    async def run(node):
        stages.append("run")
        assert runtime.store.load_opening_gate_state_sync(authority) == "awaiting_release"
        await original_run(node)

    monkeypatch.setattr(host_module, "LiveNode", FakeLiveNodeType)
    monkeypatch.setattr(FakeLiveNode, "add_strategy", add)
    monkeypatch.setattr(FakeLiveNode, "run_async", run)
    capability = _FactCapabilityReceipt()
    capability.runner_id = runtime.verified.command.runner_id
    identity = _identity()
    host = host_module.NtTradingNodeHost(
        tenant_id=runtime.verified.command.tenant_id,
        runner_id=str(runtime.verified.command.runner_id),
        runner_fact_emitter=RunnerFactEmitter(runtime.outbox, identity, lambda: None),
        capability_receipt=capability,
        runner_safety_boundary_factory=_build_runner_safety_boundary_factory(
            state_store=runtime.store, safety_policy_resolver=_Resolver()
        ),
        # The image runs the toolkit the release was built against, so the
        # toolkit judge signs no runtime log and the one pending fact
        # below is the opening gate's own.
        runtime_toolkit_identity=running(),
    )
    strategy = Strategy(runtime.spec)
    await host.deploy(runtime.spec, _credential(), release_artifact(lambda built=strategy: built))
    try:
        await asyncio.sleep(0)
        assert stages == ["add", "run"]
        assert len(await runtime.outbox.pending()) == 1
    finally:
        await host.stop(str(authority.deployment_instance_id))
        FakeLiveNode.instances.clear()
        FakeBuilder.instances.clear()
        del host, strategy
        gc.collect()


async def test_synchronous_cancel_callback_can_refuse_submit_and_persist_the_signed_refusal(
    runtime,
):
    import base64
    import json
    from time import monotonic

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    from custos.core.runner_fact import RunnerFactEmitter, runner_fact_signing_preimage
    from custos.core.runtime_log_fact import RunnerRuntimeLogEmitter, RuntimeLogRedactor
    from custos.engines.nautilus.runner_safety import RunnerSafetyOrderGate
    from tests.test_nt_trading_node_host import _FactCapabilityReceipt
    from tests.test_runner_fact_store import _identity, _runner_authority

    authority, identity = _runner_authority(runtime.verified), _identity()
    refusals = []
    logs = RunnerRuntimeLogEmitter(
        emitter=RunnerFactEmitter(runtime.outbox, identity, lambda: None),
        capability=_FactCapabilityReceipt(),
        redactor=RuntimeLogRedactor(),
    )

    def record(refusal):
        logs.emit_sync(
            authority,
            level="WARN",
            component="custos.execution.order",
            message="order_refused",
            structured_fields={"lifecycle": "refused", "reason_code": refusal.reason_code},
            correlation_id=authority.deployment_instance_id,
        )
        refusals.append(refusal)

    gate = RunnerSafetyOrderGate(
        boundary=runtime.boundary, client_order_id_len_limit=None, on_refusal=record
    )
    sent = []

    def native_cancel(order):
        # Native pending-cancel delivery is synchronous. Its user callback may
        # try another order before the original cancellation reaches the venue.
        gate.close_position(lambda *_args: pytest.fail("nested close escaped"), object())
        sent.append(order)

    started = monotonic()
    gate.cancel(native_cancel, "leftover-order")
    assert sent == ["leftover-order"]
    assert [item.reason_code for item in refusals] == ["awaiting_opening_release"]
    assert len(await runtime.outbox.pending()) == 1
    assert monotonic() - started < 2
    [pending] = await runtime.outbox.pending()
    document = json.loads(pending.payload)
    assert document["facts"][0]["message"] == "order_refused"
    assert document["facts"][0]["structured_fields"]["reason_code"] == "awaiting_opening_release"
    signature = document["signature"]
    Ed25519PublicKey.from_public_bytes(identity.public_key_bytes).verify(
        base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)),
        runner_fact_signing_preimage(document),
    )


async def test_real_native_pending_cancel_callback_records_a_nested_submit_refusal(
    runtime, tmp_path, monkeypatch
):
    import gc
    import json
    from time import monotonic

    from custos.core.runner_fact import RunnerFactEmitter
    from custos.core.runtime_log_fact import RunnerRuntimeLogEmitter, RuntimeLogRedactor
    from custos.engines.nautilus.runner_safety import RunnerSafetyOrderGate, install_order_gate
    from tests import test_cancel_still_reaches_the_venue as native
    from tests.test_nt_trading_node_host import _FactCapabilityReceipt
    from tests.test_runner_fact_store import _identity, _runner_authority

    authority = _runner_authority(runtime.verified)
    logs = RunnerRuntimeLogEmitter(
        emitter=RunnerFactEmitter(runtime.outbox, _identity(), lambda: None),
        capability=_FactCapabilityReceipt(),
        redactor=RuntimeLogRedactor(),
    )

    def record(refusal):
        logs.emit_sync(
            authority,
            level="WARN",
            component="custos.execution.order",
            message="order_refused",
            structured_fields={"lifecycle": "refused", "reason_code": refusal.reason_code},
            correlation_id=authority.deployment_instance_id,
        )

    gate = RunnerSafetyOrderGate(
        boundary=runtime.boundary, client_order_id_len_limit=None, on_refusal=record
    )
    callbacks, callback_errors = [], []

    class PendingCancelProbe(native._RestsThenCancels):
        def on_start(self):
            self._nested_order = self.order_factory.market(
                instrument_id=native._INSTRUMENT.id,
                order_side=native.OrderSide.BUY,
                quantity=native._INSTRUMENT.make_qty(1),
            )
            super().on_start()

        def on_order_accepted(self, event):
            # Seed native venue history first, then install the new gate over an
            # already resting order. This models an inherited native cache, not
            # permission for a signed deployment to start trading before its gate.
            install_order_gate(self, gate)

        def on_order_pending_cancel(self, event):
            callbacks.append(str(event.client_order_id))
            try:
                self.submit_order(self._nested_order)
            except Exception as error:
                callback_errors.append(error)

    monkeypatch.setattr(native, "_RestsThenCancels", PendingCancelProbe)
    started = monotonic()
    try:
        canceled, orders = native._run(tmp_path, bulk=False)
        assert len(callbacks) == 1
        assert callback_errors == []
        assert len(orders) == 1
        assert orders[0].status == native.OrderStatus.CANCELED
        assert canceled == [orders[0].client_order_id.value]
        assert monotonic() - started < 2
        [pending] = await runtime.outbox.pending()
        document = json.loads(pending.payload)
        assert (
            document["facts"][0]["structured_fields"]["reason_code"] == "awaiting_opening_release"
        )
    finally:
        gc.collect()


def _signed_refusal_recorder(runtime):
    from custos.core.runner_fact import RunnerFactEmitter
    from custos.core.runtime_log_fact import RunnerRuntimeLogEmitter, RuntimeLogRedactor
    from tests.test_nt_trading_node_host import _FactCapabilityReceipt
    from tests.test_runner_fact_store import _identity, _runner_authority

    authority = _runner_authority(runtime.verified)
    logs = RunnerRuntimeLogEmitter(
        emitter=RunnerFactEmitter(runtime.outbox, _identity(), lambda: None),
        capability=_FactCapabilityReceipt(),
        redactor=RuntimeLogRedactor(),
    )
    refusals = []

    def record(refusal):
        logs.emit_sync(
            authority,
            level="WARN",
            component="custos.execution.order",
            message="order_refused",
            structured_fields={"lifecycle": "refused", "reason_code": refusal.reason_code},
            correlation_id=authority.deployment_instance_id,
        )
        refusals.append(refusal)

    return record, refusals


async def test_outer_cancel_exception_preserves_deferred_signed_refusals(runtime):
    import json

    from custos.engines.nautilus.runner_safety import RunnerSafetyOrderGate

    record, refusals = _signed_refusal_recorder(runtime)
    gate = RunnerSafetyOrderGate(
        boundary=runtime.boundary, client_order_id_len_limit=None, on_refusal=record
    )

    def failing_native_cancel(_order):
        gate.close_position(lambda *_args: pytest.fail("close escaped"), object())
        raise ValueError("native cancellation failed after callback")

    with pytest.raises(ValueError, match="native cancellation failed"):
        gate.cancel(failing_native_cancel, "leftover")
    assert [item.reason_code for item in refusals] == ["awaiting_opening_release"]
    [pending] = await runtime.outbox.pending()
    assert json.loads(pending.payload)["facts"][0]["message"] == "order_refused"


async def test_nested_store_sharing_the_outbox_rechecks_its_different_authority(runtime):
    from custos.core.runner_fact import RunnerStateStore
    from custos.engines.nautilus.runner_safety import RunnerSafetyOrderGate
    from tests.test_runner_fact_store import _identity, _runner_authority

    second_store = RunnerStateStore(
        outbox=runtime.outbox,
        identity=_identity(),
        tenant_id=runtime.verified.command.tenant_id,
        runner_id=runtime.verified.command.runner_id,
        authority_resolver=_runner_authority,
    )
    stale_spec = {**runtime.spec, "generation": runtime.spec["generation"] + 1}
    boundary = await _build_runner_safety_boundary_factory(
        state_store=second_store, safety_policy_resolver=_Resolver()
    )(stale_spec)
    record, refusals = _signed_refusal_recorder(runtime)
    nested = RunnerSafetyOrderGate(
        boundary=boundary, client_order_id_len_limit=None, on_refusal=record
    )
    sent = []

    def native_cancel(order):
        nested.close_position(lambda *_args: pytest.fail("wrong authority escaped"), object())
        sent.append(order)

    runtime.gate.cancel(native_cancel, "leftover")
    assert sent == ["leftover"]
    assert [item.reason_code for item in refusals] == ["custos_runtime_control_unavailable"]
    assert len(await runtime.outbox.pending()) == 1


def _dump(database) -> list[str]:
    with sqlite3.connect(database) as connection:
        return list(connection.iterdump())


async def test_whether_a_close_would_go_out_is_asked_without_changing_anything(runtime):
    before = _dump(runtime.database)
    assert runtime.boundary.close_refusal() == "awaiting_opening_release"
    with runtime.boundary.dispatch_control():
        assert runtime.boundary.close_refusal() == "awaiting_opening_release"
    assert _dump(runtime.database) == before
    assert runtime.refusals == [] and not await runtime.outbox.pending()


@pytest.mark.parametrize("lifecycle", ["paused", "stopped", "archived"])
async def test_no_close_goes_out_once_a_newer_signed_command_is_there(runtime, lifecycle):
    """The stop that is to close a position is such a command itself."""

    def change(event):
        event["aggregate_version"] = 2
        event["payload"]["generation"] = 2
        event["payload"]["lifecycle_state"] = lifecycle

    _, _, next_command = _verified_command(mutate_event=change)
    await runtime.store.record_desired_command(
        command=next_command.command,
        command_fingerprint=next_command.command_fingerprint,
        verification_receipt=next_command.verification_receipt,
    )
    assert runtime.boundary.close_refusal() == "execution_control_unavailable"


async def test_a_gate_that_cannot_be_read_lets_no_close_out(runtime, monkeypatch):
    def broken(*_args, **_kwargs):
        raise OSError("disk I/O error")

    # The order gate judges inside its own control action; what it cannot read there
    # is a refusal of the action itself.
    monkeypatch.setattr(runtime.store, "_order_gate_verdict", broken)
    assert runtime.boundary.close_refusal() == "execution_control_unavailable"
    monkeypatch.undo()
    monkeypatch.setattr(runtime.store, "_order_gate_verdict", lambda *_args: "released")
    monkeypatch.setattr(runtime.boundary, "assert_opening_released", broken)
    assert runtime.boundary.close_refusal() == "opening_gate_unavailable", (
        "a released verdict is read again through the strict gate"
    )
    monkeypatch.setattr(runtime.boundary, "platform_opening_gate", None)
    assert runtime.boundary.close_refusal() is None, "a lane without a signed gate"


async def test_another_thread_waits_for_the_outer_control_connection(runtime):
    import gc

    from custos.engines.nautilus.runner_safety import RunnerSafetyOrderGate

    gc.collect()
    record, refusals = _signed_refusal_recorder(runtime)
    gate = RunnerSafetyOrderGate(
        boundary=runtime.boundary, client_order_id_len_limit=None, on_refusal=record
    )
    entered = Event()

    def request_close():
        entered.set()
        gate.close_position(lambda *_args: pytest.fail("close escaped"), object())

    with ThreadPoolExecutor(max_workers=1) as executor:
        with runtime.boundary.dispatch_control():
            pending = executor.submit(request_close)
            assert entered.wait(timeout=2)
            assert not pending.done()
        pending.result(timeout=2)
    assert [item.reason_code for item in refusals] == ["awaiting_opening_release"]
    assert len(await runtime.outbox.pending()) == 1


# A running node whose own signed command has been replaced by a later one.
#
# Every case below starts from the real release path: the opening fixture's store,
# signed gate, process lease and acknowledgement. What is asserted first is that the
# gate really is released, so a refusal further down cannot come from a gate that was
# never open.

from tests._retiring_order_gate import (  # noqa: E402
    INSTRUMENT,
    Cache,
    apply,
    boundary_for,
    current_verified,
    order,
    order_gate,
    record,
    release,
    reservation_count,
    signed_successor,
)
from tests.test_opening_release_ack_transaction import opening as opening  # noqa: E402


def _verdict(boundary):
    with boundary.dispatch_control() as verdict:
        return verdict


def _position():
    return SimpleNamespace(instrument_id=INSTRUMENT)


def _native_close(cache, sent, client_order_id="native-close"):
    """Stands in for NautilusTrader's close: the order it builds is in the cache."""

    def close(*_args, **_kwargs):
        cache.rest(order(client_order_id, reduce_only=True))
        sent.append(client_order_id)

    return close


def _drop_guards(connection, table):
    """Remove the retention guards of one table so a case can damage its rows on purpose."""
    for (name,) in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name=? AND sql LIKE '%BEFORE%'",
        (table,),
    ).fetchall():
        connection.execute(f"DROP TRIGGER {name}")


def _tamper(store, table, statement, parameters=()):
    """Damage rows past their guards, then put the guards back: the storage schema is
    itself checked, so leaving them dropped would be a different failure."""
    with store._outbox._connect() as connection:
        guards = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND tbl_name=? "
            "AND sql LIKE '%BEFORE%'",
            (table,),
        ).fetchall()
        _drop_guards(connection, table)
        connection.execute(statement, parameters)
        for (sql,) in guards:
            connection.execute(sql)


@pytest.fixture
async def retiring(opening, request):
    """A released node with one open long of six, and its order gate."""
    store, registry, lease, gate, *_ = opening
    if getattr(request, "param", None) == "applied":
        await apply(
            store,
            await current_verified(store, gate.authority.deployment_instance_id),
            delivery_id="delivery-running",
        )
    await release(opening)
    cache = Cache()
    boundary = boundary_for(store, gate, cache)
    refusals: list = []
    return SimpleNamespace(
        opening=opening,
        store=store,
        registry=registry,
        lease=lease,
        gate=gate,
        cache=cache,
        boundary=boundary,
        order_gate=order_gate(boundary, refusals),
        refusals=refusals,
    )


@pytest.mark.parametrize("retiring", [None, "applied"], indirect=True)
@pytest.mark.parametrize(
    ("lifecycle", "generation"),
    [("stopped", 2), ("paused", 2), ("archived", 2), ("running", 2)],
)
async def test_a_released_node_cancels_and_reduces_only_under_a_newer_command(
    retiring, lifecycle, generation
):
    await record(retiring.store, signed_successor(generation, lifecycle))
    sent: list = []
    gate = retiring.order_gate

    assert _verdict(retiring.boundary) == "superseded_released"
    gate.cancel(sent.append, "resting-entry")
    assert gate.submit_order(sent.append, order("plain-close", quantity="2")) is False
    assert gate.submit_order(sent.append, order("entry", side="BUY", quantity="1")) is False
    assert gate.submit_order(sent.append, order("stop", reduce_only=True, order_type="STOP_MARKET"))
    gate.close_position(_native_close(retiring.cache, sent), _position())
    assert [item if isinstance(item, str) else item.client_order_id for item in sent] == [
        "resting-entry",
        "stop",
        "native-close",
    ]
    assert [item.reason_code for item in retiring.refusals] == [
        "superseded_plain_order",
        "superseded_risk_increasing",
    ]
    assert reservation_count(retiring.store) == 0
    assert retiring.boundary.close_refusal() is None
    assert retiring.boundary.close_refusal(plain=True) == "superseded_plain_order"


async def test_without_a_newer_command_the_same_node_trades_normally(retiring):
    sent: list = []
    assert _verdict(retiring.boundary) == "released"
    assert retiring.order_gate.submit_order(sent.append, order("plain-close", quantity="2"))
    assert [item.client_order_id for item in sent] == ["plain-close"]
    assert retiring.boundary.close_refusal(plain=True) is None


async def test_a_node_never_released_may_only_cancel_under_a_newer_command(opening):
    store, _, _, gate, *_ = opening
    assert gate.current_trading_gate() == "awaiting_release", "precondition: never released"
    cache = Cache()
    boundary = boundary_for(store, gate, cache)
    refusals: list = []
    gate_for_orders = order_gate(boundary, refusals)
    await record(store, signed_successor(2, "stopped"))
    sent: list = []

    assert _verdict(boundary) == "superseded_unreleased"
    gate_for_orders.cancel(sent.append, "resting-entry")
    assert gate_for_orders.submit_order(sent.append, order("stop", reduce_only=True)) is False
    assert sent == ["resting-entry"]
    assert [item.reason_code for item in refusals] == ["opening_gate_superseded"]
    assert boundary.close_refusal() == "opening_gate_superseded"
    assert boundary.close_refusal(plain=True) == "opening_gate_superseded"


@pytest.mark.parametrize("lifecycle", ["paused", "stopped", "archived"])
async def test_a_node_without_a_process_lease_keeps_nothing_under_a_newer_command(
    runtime, lifecycle
):
    await record(runtime.store, signed_successor(2, lifecycle))
    cancelled: list = []
    runtime.gate.cancel(cancelled.append, "old-generation-order")
    assert cancelled == []
    assert runtime.boundary.close_refusal() == "execution_control_unavailable"


class _ClaimedForPapertrade:
    """A process lease as a Papertrade deployment holds it: the same claim, its spec's
    connector ``papertrade``. Everything else is the lease's own."""

    class _Context:
        def __init__(self, context) -> None:
            self._context = context

        def __getattr__(self, name):
            return getattr(self._context, name)

        @property
        def spec(self) -> dict:
            return {**self._context.spec, "connector": "papertrade"}

    def __init__(self, lease) -> None:
        self._lease = lease

    def __getattr__(self, name):
        return getattr(self._lease, name)

    @property
    def context(self):
        return self._Context(self._lease.context)


async def test_a_papertrade_node_keeps_nothing_under_a_newer_command(retiring):
    """Papertrade drains a signed stop through its own bounded path, so the order gate
    gives it no retiring window: under a later command for the same spec it may not even
    cancel, as with no lease at all."""
    await record(retiring.store, signed_successor(2, "stopped"))
    assert _verdict(retiring.boundary) == "superseded_released", "precondition: retiring"
    retiring.gate._process_lease = _ClaimedForPapertrade(retiring.lease)
    sent: list = []
    retiring.order_gate.cancel(sent.append, "resting-entry")
    assert retiring.order_gate.submit_order(sent.append, order("stop", reduce_only=True)) is False
    assert sent == []
    assert retiring.boundary.close_refusal() == "execution_control_unavailable"
    assert retiring.boundary.close_refusal(plain=True) == "execution_control_unavailable"
    assert "OpeningGateGenerationDiffers" in _refusal_cause(retiring.boundary)


async def test_a_successor_marked_applied_ends_the_window_by_its_status_alone(retiring):
    """A second line: production writes an applied successor together with its applied row,
    whose higher generation ends the window first. The status ends it as well -- damaged
    on purpose here, with no applied row moved."""
    await record(retiring.store, signed_successor(2, "stopped"))
    assert _verdict(retiring.boundary) == "superseded_released", "precondition: retiring"
    _tamper(
        retiring.store,
        "desired_deployments",
        "UPDATE desired_deployments SET desired_status='applied'",
    )
    sent: list = []
    retiring.order_gate.cancel(sent.append, "resting-entry")
    assert sent == []
    assert retiring.boundary.close_refusal() == "execution_control_unavailable"
    assert "has taken effect" in _refusal_cause(retiring.boundary)


async def test_a_held_released_node_is_asked_for_a_close_under_a_newer_command(retiring):
    await record(retiring.store, signed_successor(2, "stopped"))
    assert retiring.boundary.close_refusal() is None


async def test_a_command_for_another_spec_shuts_the_old_node_out_entirely(retiring):
    await record(retiring.store, signed_successor(2, "running", spec_change=True))
    sent: list = []
    retiring.order_gate.cancel(sent.append, "resting-entry")
    assert sent == []
    assert retiring.boundary.close_refusal() == "execution_control_unavailable"
    await record(retiring.store, signed_successor(3, "stopped", spec_change=True))
    retiring.order_gate.cancel(sent.append, "resting-entry")
    assert sent == []
    assert retiring.boundary.close_refusal() == "execution_control_unavailable"


async def test_the_same_spec_keeps_the_old_node_retiring_through_later_commands(retiring):
    await record(retiring.store, signed_successor(2, "running"))
    assert _verdict(retiring.boundary) == "superseded_released"
    await record(retiring.store, signed_successor(3, "stopped"))
    assert _verdict(retiring.boundary) == "superseded_released"


def _instance(retiring):
    return str(retiring.gate.authority.deployment_instance_id)


def _drop_running_history(retiring):
    _tamper(
        retiring.store,
        "runner_opening_lifecycle",
        "DELETE FROM runner_opening_lifecycle WHERE instance_id=? AND generation=1",
        (_instance(retiring),),
    )


def _permission_fingerprint_differs(retiring):
    _tamper(
        retiring.store,
        "runner_opening_permissions",
        "UPDATE runner_opening_permissions SET command_fingerprint='0'||substr(command_fingerprint,2)",
    )


def _permission_epoch_differs(retiring):
    _tamper(
        retiring.store,
        "runner_opening_permissions",
        "UPDATE runner_opening_permissions SET process_epoch=process_epoch+1",
    )


def _receipt_bytes_changed(retiring):
    _tamper(
        retiring.store,
        "runner_opening_acknowledgements",
        "UPDATE runner_opening_acknowledgements SET signed_fact_batch=CAST("
        "replace(CAST(signed_fact_batch AS TEXT),'acknowledged','acknowledgeD') AS BLOB)",
    )


@pytest.mark.parametrize(
    "damage",
    [
        _drop_running_history,
        _permission_fingerprint_differs,
        _permission_epoch_differs,
        _receipt_bytes_changed,
    ],
)
async def test_damaged_retirement_evidence_refuses_even_a_cancel(retiring, damage):
    await record(retiring.store, signed_successor(2, "stopped"))
    damage(retiring)
    sent: list = []
    retiring.order_gate.cancel(sent.append, "resting-entry")
    assert sent == []
    assert retiring.boundary.close_refusal() == "execution_control_unavailable"
    assert "schema" not in _refusal_cause(retiring.boundary), "refused for another reason"


def _refusal_cause(boundary) -> str:
    """Every reason, outermost first, why the order gate's control action was refused."""
    try:
        with boundary.dispatch_control():
            return ""
    except Exception as error:  # noqa: BLE001 - read back, not handled
        chain = []
        current: BaseException | None = error
        while current is not None:
            chain.append(f"{type(current).__name__}: {current}")
            current = current.__cause__ or current.__context__
        return " | ".join(chain)


async def test_a_never_released_node_without_its_running_history_is_refused(opening):
    store, _, _, gate, *_ = opening
    boundary = boundary_for(store, gate, Cache())
    await record(store, signed_successor(2, "stopped"))
    assert _verdict(boundary) == "superseded_unreleased", "precondition: retiring, unreleased"
    _tamper(
        store,
        "runner_opening_lifecycle",
        "DELETE FROM runner_opening_lifecycle WHERE generation=1",
    )
    sent: list = []
    order_gate(boundary, []).cancel(sent.append, "resting-entry")
    assert sent == []
    assert "running command history" in _refusal_cause(boundary)


async def test_a_permission_read_that_fails_is_never_read_as_unreleased(retiring, monkeypatch):
    import custos.core.opening_release_state as release_state

    await record(retiring.store, signed_successor(2, "stopped"))

    def unreadable(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(release_state, "_verified_ack", unreadable)
    sent: list = []
    retiring.order_gate.cancel(sent.append, "resting-entry")
    assert sent == []
    assert retiring.boundary.close_refusal() == "execution_control_unavailable"


@pytest.mark.parametrize(
    ("column", "value"),
    [("command_fingerprint", "f" * 64), ("deployment_spec_digest", "e" * 64)],
)
async def test_an_applied_row_at_the_node_generation_must_be_the_node_itself(
    retiring, column, value
):
    await apply(
        retiring.store,
        await current_verified(retiring.store, retiring.gate.authority.deployment_instance_id),
        delivery_id="delivery-running",
    )
    await record(retiring.store, signed_successor(2, "stopped"))
    assert _verdict(retiring.boundary) == "superseded_released", "precondition: untouched"
    # Damaged on purpose: the production path only ever writes the node's own row here.
    _tamper(
        retiring.store,
        "applied_deployments",
        f"UPDATE applied_deployments SET {column}=? WHERE deployment_instance_id=?",
        (value, _instance(retiring)),
    )
    sent: list = []
    retiring.order_gate.cancel(sent.append, "resting-entry")
    assert sent == []


async def test_a_process_restarted_on_the_old_generation_never_inherits_the_release(opening):
    from custos.core.execution_reservation_store import PlatformOpeningGate
    from custos.engines.nautilus.platform_account_identity import (
        resolve_platform_account_identity,
    )
    from custos.engines.nautilus.venue_binance import build_exec_client_config_sandbox

    store, registry, lease, gate, *_ = opening
    await release(opening)
    account = resolve_platform_account_identity(
        lease._account.context,
        build_exec_client_config_sandbox(lease._account.context.spec, {}, ["1 USDT"]),
    )
    lease.close()
    restarted = registry.claim_closed(store, account)
    try:
        assert restarted.owner_id != lease.owner_id
        restarted_gate = PlatformOpeningGate(store, gate.authority)
        restarted_gate.bind_process_lease(restarted)
        boundary = boundary_for(store, restarted_gate, Cache())
        await record(store, signed_successor(2, "stopped"))
        assert _verdict(boundary) == "superseded_unreleased"
    finally:
        restarted.close()


async def test_a_successor_that_is_still_being_stopped_keeps_the_window_open(retiring):
    await record(retiring.store, signed_successor(2, "stopped"))
    with retiring.store._outbox._connect() as connection:
        assert (
            connection.execute("SELECT desired_status FROM desired_deployments").fetchone()[0]
            == "recorded"
        )
    assert _verdict(retiring.boundary) == "superseded_released"


async def test_an_exhausted_successor_keeps_the_window_open(retiring):
    import time

    successor = signed_successor(2, "paused")
    await record(retiring.store, successor)
    await retiring.store.record_in_progress_lease(
        delivery_id="delivery-paused",
        verified=successor,
        lease_until_ns=time.time_ns() + 60_000_000_000,
    )
    await retiring.store.commit_verified_terminal_outcome(
        delivery_id="delivery-paused",
        verified=successor,
        outcome="retry_exhausted",
        reason_code="retry_exhausted",
    )
    with retiring.store._outbox._connect() as connection:
        assert (
            connection.execute("SELECT desired_status FROM desired_deployments").fetchone()[0]
            == "quarantined"
        )
    assert _verdict(retiring.boundary) == "superseded_released"
    sent: list = []
    retiring.order_gate.cancel(sent.append, "resting-entry")
    assert sent == ["resting-entry"]


async def test_an_applied_successor_ends_the_window(retiring):
    successor = signed_successor(2, "paused")
    await record(retiring.store, successor)
    await apply(retiring.store, successor, delivery_id="delivery-paused")
    sent: list = []
    retiring.order_gate.cancel(sent.append, "resting-entry")
    assert sent == []
    assert retiring.boundary.close_refusal() == "execution_control_unavailable"


async def test_an_unknown_successor_status_is_an_error(retiring):
    await record(retiring.store, signed_successor(2, "stopped"))
    # Damaged on purpose: no production path writes this status.
    _tamper(
        retiring.store,
        "desired_deployments",
        "UPDATE desired_deployments SET desired_status='unknown'",
    )
    sent: list = []
    retiring.order_gate.cancel(sent.append, "resting-entry")
    assert sent == []
    assert retiring.boundary.close_refusal() == "execution_control_unavailable"


@pytest.mark.parametrize("applied", ["absent", "the_node", "higher"])
async def test_the_applied_generation_decides_whether_the_successor_took_effect(retiring, applied):
    await apply(
        retiring.store,
        await current_verified(retiring.store, retiring.gate.authority.deployment_instance_id),
        delivery_id="delivery-running",
    )
    await record(retiring.store, signed_successor(2, "stopped"))
    # Damaged on purpose where the row is absent or ahead: real outcomes reach those only
    # by applying a command, which this case keeps out of the way.
    if applied == "absent":
        _tamper(retiring.store, "applied_deployments", "DELETE FROM applied_deployments")
    elif applied == "higher":
        _tamper(
            retiring.store, "applied_deployments", "UPDATE applied_deployments SET generation=2"
        )
    sent: list = []
    retiring.order_gate.cancel(sent.append, "resting-entry")
    if applied == "higher":
        assert sent == []
        assert retiring.boundary.close_refusal() == "execution_control_unavailable"
    else:
        assert _verdict(retiring.boundary) == "superseded_released"
        assert sent == ["resting-entry"]


async def test_a_resumed_successor_after_an_applied_one_keeps_the_first_node_out(retiring):
    paused = signed_successor(2, "paused")
    await record(retiring.store, paused)
    await apply(retiring.store, paused, delivery_id="delivery-paused")
    await record(retiring.store, signed_successor(3, "running"))
    sent: list = []
    retiring.order_gate.cancel(sent.append, "resting-entry")
    assert sent == []


async def test_a_newer_command_leaves_every_strict_reader_closed(retiring):
    from custos.core.execution_reservation_store import RunnerOpeningGateClosed
    from custos.core.runner_fact import RunnerStateAuthorityError

    await record(retiring.store, signed_successor(2, "stopped"))
    with pytest.raises(RunnerOpeningGateClosed):
        retiring.gate.assert_released()
    assert retiring.gate.current_trading_gate() == "awaiting_release"
    with pytest.raises(RunnerStateAuthorityError):
        retiring.store.load_opening_gate_state_sync(retiring.gate.authority)
    with pytest.raises(RunnerStateAuthorityError):
        with retiring.gate.control_action():
            pass
    with retiring.boundary.dispatch_control():
        with pytest.raises(RunnerStateAuthorityError):
            retiring.store.defer_opening_dispatch_until_commit(
                retiring.gate.authority, lambda: None
            )
        with pytest.raises(RunnerStateAuthorityError):
            retiring.store.papertrade_risk_policy_deadline_ns(
                retiring.gate.authority, retiring.boundary.policy_id, {}
            )


async def test_without_a_newer_command_the_strict_readers_report_the_release(retiring):
    assert retiring.gate.current_trading_gate() == "released"
    assert retiring.store.load_opening_gate_state_sync(retiring.gate.authority) in {
        "awaiting_release",
        "released",
    }


async def test_a_successor_waits_for_the_action_in_flight_then_only_reductions_pass(retiring):
    successor = signed_successor(2, "stopped")
    entered = Event()

    def retire():
        entered.set()
        asyncio.run(record(retiring.store, successor))

    with ThreadPoolExecutor(max_workers=1) as executor:
        with retiring.boundary.dispatch_control():
            pending = executor.submit(retire)
            assert entered.wait(timeout=2)
            assert not pending.done()
        pending.result(timeout=5)
    sent: list = []
    retiring.order_gate.cancel(sent.append, "resting-entry")
    assert retiring.order_gate.submit_order(sent.append, order("entry", side="BUY")) is False
    assert sent == ["resting-entry"]
    assert [item.reason_code for item in retiring.refusals] == ["superseded_risk_increasing"]


async def test_a_newer_command_for_another_runner_mode_or_tenant_is_not_recorded(retiring):
    from uuid import uuid4

    from custos.core.runner_fact import RunnerFactError

    successor = signed_successor(2, "stopped")
    for field, value in (("tenant_id", "other"), ("mode", "live"), ("runner_id", uuid4())):
        command = successor.command.model_copy(update={field: value})
        with pytest.raises((RunnerFactError, ValueError)):
            await retiring.store.record_desired_command(
                command=command,
                command_fingerprint=successor.command_fingerprint,
                verification_receipt=successor.verification_receipt,
            )
    await record(retiring.store, successor)
    assert _verdict(retiring.boundary) == "superseded_released"


def _released_reentry(retiring, sent, inner):
    def cancel(order_id):
        inner()
        sent.append(order_id)

    return cancel


async def test_a_reentrant_action_restores_the_outer_verdict(retiring):
    await record(retiring.store, signed_successor(2, "stopped"))
    sent: list = []
    gate = retiring.order_gate
    boundary = retiring.boundary
    stack = boundary._verdicts.frames

    def inner():
        depth = len(stack)
        outer = stack[-1]
        assert gate.submit_order(sent.append, order("stop", reduce_only=True))
        assert gate.submit_order(sent.append, order("entry", side="BUY")) is False
        assert len(stack) == depth and stack[-1] is outer

    gate.cancel(_released_reentry(retiring, sent, inner), "resting-entry")
    assert gate.submit_order(sent.append, order("entry-after", side="BUY")) is False
    assert stack == []
    assert [getattr(item, "client_order_id", item) for item in sent] == ["stop", "resting-entry"]
    assert [item.reason_code for item in retiring.refusals] == [
        "superseded_risk_increasing",
        "superseded_risk_increasing",
    ]


async def test_an_inner_failure_leaves_the_outer_verdict_in_place(retiring):
    await record(retiring.store, signed_successor(2, "stopped"))
    sent: list = []
    gate = retiring.order_gate
    stack = retiring.boundary._verdicts.frames

    def inner():
        def broken(*_args, **_kwargs):
            raise ValueError("native submit failed")

        with pytest.raises(ValueError):
            gate.submit_order(broken, order("stop", reduce_only=True))
        assert len(stack) == 1
        assert gate.submit_order(sent.append, order("stop-2", reduce_only=True))

    gate.cancel(_released_reentry(retiring, sent, inner), "resting-entry")
    assert stack == []
    assert retiring.store._outbox._opening_control.connection is None


async def test_without_a_newer_command_a_reentrant_action_is_released(retiring):
    sent: list = []
    gate = retiring.order_gate

    def inner():
        assert retiring.boundary._verdicts.frames[-1][1] == "released"
        assert gate.submit_order(sent.append, order("plain-close", quantity="2"))

    gate.cancel(_released_reentry(retiring, sent, inner), "resting-entry")
    assert [getattr(item, "client_order_id", item) for item in sent] == [
        "plain-close",
        "resting-entry",
    ]


async def test_a_lease_that_fails_after_the_action_still_empties_the_stack(retiring, monkeypatch):
    from custos.core.platform_process_fence import PlatformFenceError

    await record(retiring.store, signed_successor(2, "stopped"))
    calls = {"n": 0}
    original = retiring.store.retiring_snapshot_on_control

    def fails_after(connection, context):
        calls["n"] += 1
        if calls["n"] == 2:
            raise PlatformFenceError("platform_owner_stale")
        return original(connection, context)

    monkeypatch.setattr(retiring.store, "retiring_snapshot_on_control", fails_after)
    with pytest.raises(PlatformFenceError):
        retiring.order_gate.cancel(lambda _order: None, "resting-entry")
    assert retiring.boundary._verdicts.frames == []
    assert retiring.store._outbox._opening_control.connection is None


async def test_a_commit_failure_still_empties_the_stack(retiring, monkeypatch):
    await record(retiring.store, signed_successor(2, "stopped"))
    outbox = retiring.store._outbox
    connect = outbox._connect

    class _FailingCommit:
        def __init__(self, connection):
            self._connection = connection

        def commit(self):
            raise sqlite3.OperationalError("disk I/O error")

        def __getattr__(self, name):
            return getattr(self._connection, name)

    monkeypatch.setattr(outbox, "_connect", lambda: _FailingCommit(connect()))
    with pytest.raises(sqlite3.OperationalError):
        retiring.order_gate.cancel(lambda _order: None, "resting-entry")
    assert retiring.boundary._verdicts.frames == []
    assert outbox._opening_control.connection is None


async def test_an_action_from_a_commit_callback_is_judged_again(retiring):
    await record(retiring.store, signed_successor(2, "stopped"))
    sent: list = []
    gate = retiring.order_gate
    seen: list = []

    def after_commit():
        seen.append(list(retiring.boundary._verdicts.frames))
        assert gate.submit_order(sent.append, order("stop", reduce_only=True))

    def cancel(order_id):
        retiring.store._outbox._opening_control.after_commit.append(after_commit)
        sent.append(order_id)

    gate.cancel(cancel, "resting-entry")
    assert seen == [[]]
    assert [getattr(item, "client_order_id", item) for item in sent] == ["resting-entry", "stop"]


async def test_another_thread_never_sees_the_outer_verdict(retiring):
    await record(retiring.store, signed_successor(2, "stopped"))
    entered = Event()
    answers: list = []

    def ask():
        entered.set()
        answers.append((len(retiring.boundary._verdicts.frames), retiring.boundary.close_refusal()))

    with ThreadPoolExecutor(max_workers=1) as executor:
        with retiring.boundary.dispatch_control():
            pending = executor.submit(ask)
            assert entered.wait(timeout=2)
            assert not pending.done()
        pending.result(timeout=5)
    assert answers == [(0, None)]


async def test_an_empty_stack_falls_back_to_the_strict_gate(retiring):
    from custos.core.execution_reservation_store import RunnerOpeningGateClosed

    await record(retiring.store, signed_successor(2, "stopped"))
    with pytest.raises(RunnerOpeningGateClosed):
        retiring.boundary._require_risk_increasing_allowed()


async def test_an_order_list_under_a_newer_command_is_refused_before_any_bookkeeping(retiring):
    await record(retiring.store, signed_successor(2, "stopped"))
    legs = SimpleNamespace(orders=(order("stop", reduce_only=True), order("entry", side="BUY")))
    sent: list = []
    assert retiring.order_gate.submit_order_list(sent.append, legs) is False
    assert sent == []
    assert retiring.boundary._unsettled_reductions == {}
    assert retiring.boundary._risk_reducing_order_ids == set()
    assert {item.reason_code for item in retiring.refusals} == {"superseded_risk_increasing"}


async def test_without_a_newer_command_an_order_list_is_judged_leg_by_leg(retiring):
    legs = SimpleNamespace(orders=(order("stop", reduce_only=True),))
    sent: list = []
    assert retiring.order_gate.submit_order_list(lambda order_list: sent.append(order_list), legs)
    assert retiring.boundary._unsettled_reductions == {"stop": (INSTRUMENT, Decimal("6"))}


async def test_on_a_margin_account_only_reduce_only_orders_leave_after_a_newer_command(
    retiring,
):
    await record(retiring.store, signed_successor(2, "stopped"))
    sent: list = []
    gate = retiring.order_gate
    cache = retiring.cache

    def modify(client_order_id, *_args):
        # The venue has the amendment and has not answered yet.
        cache.order(client_order_id).is_pending_update = True
        sent.append(("modify", str(client_order_id)))

    assert gate.submit_order(sent.append, order("plain", quantity="1")) is False
    assert gate.submit_order(sent.append, order("plain-quote", quantity="10", quote=True)) is False
    cache.rest(
        order("resting-stop", reduce_only=True, order_type="STOP_MARKET", trigger_price="90")
    )
    cache.rest(order("resting-plain", quantity="1", price="120", order_type="LIMIT"))
    gate.close_all_positions(_native_close(cache, sent, "close-default"), INSTRUMENT)
    gate.close_all_positions(
        _native_close(cache, sent, "close-true"), INSTRUMENT, None, None, None, None, True
    )
    gate.close_all_positions(
        _native_close(cache, sent, "close-false-positional"),
        INSTRUMENT,
        None,
        None,
        None,
        None,
        False,
    )
    gate.close_position(
        _native_close(cache, sent, "close-false-keyword"), _position(), reduce_only=False
    )
    assert gate.submit_order(
        sent.append, order("ro-quote", quantity="10", quote=True, reduce_only=True)
    )
    gate.modify_order(modify, "resting-stop", trigger_price=Decimal("89"))
    gate.modify_order(modify, "resting-plain", price=Decimal("121"))
    gate.modify_order(modify, "resting-stop", trigger_price=Decimal("88"))
    assert [getattr(item, "client_order_id", item) for item in sent] == [
        "close-default",
        "close-true",
        "ro-quote",
        ("modify", "resting-stop"),
    ]
    assert [item.reason_code for item in retiring.refusals] == [
        "superseded_plain_order",
        "superseded_risk_increasing",
        "custos_runner_native_plain_close_bypasses_the_gate",
        "custos_runner_native_plain_close_bypasses_the_gate",
        "superseded_plain_order",
        "order_modification_pending",
    ]
    assert retiring.boundary.close_refusal(plain=True) == "superseded_plain_order"
    assert retiring.boundary.close_refusal() is None


def _spot(retiring, account_type="CASH"):
    """Rebind the same released node as a spot account, with the cache's account type."""
    from nautilus_trader.model import AccountType

    cache = Cache(account_type=getattr(AccountType, account_type) if account_type else False)
    retiring.cache = cache
    retiring.boundary = boundary_for(
        retiring.store, retiring.gate, cache, account_model="spot", venue="BINANCE"
    )
    retiring.refusals.clear()
    retiring.order_gate = order_gate(retiring.boundary, retiring.refusals)
    return retiring


async def test_on_a_spot_account_a_plain_close_within_the_position_leaves_after_a_newer_command(
    retiring,
):
    _spot(retiring)
    await record(retiring.store, signed_successor(2, "stopped"))
    sent: list = []
    gate = retiring.order_gate

    assert retiring.boundary.close_refusal(plain=True) is None
    assert gate.submit_order(sent.append, order("stop", quantity="4", order_type="STOP_MARKET"))
    assert gate.submit_order(sent.append, order("close-too-much", quantity="3")) is False
    assert gate.submit_order(sent.append, order("buy", side="BUY", quantity="1")) is False
    retiring.cache.rest(order("resting-plain", quantity="2", price="120", order_type="LIMIT"))
    gate.modify_order(lambda *_args: sent.append("modified"), "resting-plain", price=Decimal("1"))
    assert [getattr(item, "client_order_id", item) for item in sent] == ["stop"]
    assert [item.reason_code for item in retiring.refusals] == [
        "superseded_risk_increasing",
        "superseded_risk_increasing",
        "superseded_plain_order",
    ]
    assert reservation_count(retiring.store) == 0


async def test_on_a_spot_account_without_a_newer_command_the_room_rule_alone_decides(retiring):
    _spot(retiring)
    sent: list = []
    assert retiring.order_gate.submit_order(sent.append, order("stop", quantity="6"))
    assert retiring.order_gate.submit_order(sent.append, order("more", quantity="1")) is False
    assert [item.reason_code for item in retiring.refusals] == [
        "custos_runner_notional_policy_rejected"
    ]


@pytest.mark.parametrize("account", [None, "MARGIN", "unreadable"])
async def test_a_spot_connector_the_cache_does_not_confirm_is_treated_as_margin(retiring, account):
    from structlog.testing import capture_logs

    _spot(retiring, None if account in {None, "unreadable"} else account)
    if account == "unreadable":
        retiring.cache.account_error = RuntimeError("account unavailable")
    await record(retiring.store, signed_successor(2, "stopped"))
    with capture_logs() as events:
        assert retiring.boundary.close_refusal(plain=True) == "superseded_plain_order"
        assert (
            retiring.order_gate.submit_order(lambda _order: None, order("close", quantity="1"))
            is False
        )
    assert [item.reason_code for item in retiring.refusals] == ["superseded_plain_order"]
    differs = [event for event in events if event["event"] == "runner_account_model_differs"]
    assert len(differs) == 1
    if account == "MARGIN":
        assert "MARGIN" in differs[0]["cache_account_type"]
    else:
        assert differs[0]["cache_account_type"] == "unavailable"


async def test_a_spot_connector_the_cache_confirms_lets_the_plain_close_be_asked(retiring):
    _spot(retiring, "CASH")
    await record(retiring.store, signed_successor(2, "stopped"))
    assert retiring.boundary.close_refusal(plain=True) is None


def test_papertrade_and_spot_connectors_install_and_an_unknown_one_is_refused():
    from custos.core.order_reservation_boundary import RunnerReservationBoundary
    from custos.engines.nautilus.host import NtTradingNodeHost
    from tests.engines.nautilus.test_runner_safety_execution_boundary import (
        DEPLOYMENT_INSTANCE_ID,
        POLICY_ID,
        _breaker,
        _GatedStrategy,
        _Store,
    )

    def _boundary(store):
        # No semantics yet: the gate binds the cache semantics with the account model.
        return RunnerReservationBoundary(
            store=store,
            runtime_id=DEPLOYMENT_INSTANCE_ID,
            policy_id=POLICY_ID,
            fallback_breaker=_breaker(),
            trading_mode="testnet",
        )

    host = NtTradingNodeHost()
    recorder = SimpleNamespace(record_local_refusal=lambda **_fields: None)
    installed = {}
    for connector in ("papertrade", "BINANCE", "sodex_perpetual"):
        boundary = _boundary(_Store([]))
        host._install_order_gate(
            _GatedStrategy(),
            object(),
            boundary,
            recorder,
            None,
            deployment_instance_id="instance-1",
            forwarding_failure=lambda *_args: None,
            connector=connector,
        )
        installed[connector] = boundary._semantics._account_model
    assert installed == {"papertrade": "margin", "BINANCE": "spot", "sodex_perpetual": "margin"}
    with pytest.raises(NotImplementedError):
        host._install_order_gate(
            _GatedStrategy(),
            object(),
            _boundary(_Store([])),
            recorder,
            None,
            deployment_instance_id="instance-1",
            forwarding_failure=lambda *_args: None,
            connector="kraken",
        )


async def test_a_frozen_breaker_and_a_newer_command_each_keep_their_own_refusals(retiring):
    retiring.boundary.fallback_breaker.fail_closed("review_freeze")
    await record(retiring.store, signed_successor(2, "stopped"))
    with retiring.store._outbox._connect() as connection:
        before = connection.execute("SELECT * FROM runner_breaker_state").fetchall()
    sent: list = []
    gate = retiring.order_gate
    assert gate.submit_order(sent.append, order("stop", reduce_only=True))
    assert gate.submit_order(sent.append, order("entry", side="BUY")) is False
    with retiring.store._outbox._connect() as connection:
        assert connection.execute("SELECT * FROM runner_breaker_state").fetchall() == before
    assert retiring.boundary.fallback_breaker.frozen
    assert [item.reason_code for item in retiring.refusals] == ["superseded_risk_increasing"]


async def test_an_entry_accepted_before_a_newer_command_can_be_protected_after_it(retiring):
    sent: list = []
    gate = retiring.order_gate
    retiring.cache.positions.clear()
    entry = retiring.cache.rest(
        order("entry", side="BUY", quantity="3", price="100", order_type="LIMIT")
    )
    await record(retiring.store, signed_successor(2, "stopped"))
    # The venue fills the resting entry only now.
    entry.is_closed = True
    retiring.cache.hold("3")
    assert gate.submit_order(sent.append, order("stop", quantity="3", reduce_only=True))
    gate.cancel(sent.append, "other-entry")
    gate.close_position(_native_close(retiring.cache, sent), _position())
    assert [getattr(item, "client_order_id", item) for item in sent] == [
        "stop",
        "other-entry",
        "native-close",
    ]
