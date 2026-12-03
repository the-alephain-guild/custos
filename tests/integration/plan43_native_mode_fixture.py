"""Opt-in fixed Native Host fixture for Crucible's isolated MODE/NATS test."""

import asyncio
import base64
import gc
import hashlib
import io
import ipaddress
import json
import math
import os
import signal
import sqlite3
import sys
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from importlib import import_module
from importlib.metadata import version
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import UUID, uuid4

import nats
import nautilus_trader
import nautilus_trader.adapters.papertrade as adapter
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from custos_toolkit.contracts.engine_profile import ENGINE_PROFILE_ID
from custos_toolkit.contracts.strategy_execution import (
    StrategyArtifactRefV1,
    StrategyExecutionContextV1,
    parse_and_freeze_json_object,
)
from nats.js.errors import NotFoundError
from nautilus_trader.model import (
    OmsType,
)

import tests
from custos.artifacts.activation import ActivatedStrategyProviderV1
from custos.artifacts.local_context import prepare_local_strategy_material
from custos.artifacts.policy import ArchiveLimitsV1
from custos.core.engine_protocol import EngineLifecycleAuthority
from custos.core.platform_process_fence import PlatformProcessRegistry
from custos.core.platform_process_identity import PlatformFenceError
from custos.engines.nautilus import papertrade_platform_opening as opening
from custos.engines.nautilus import production_preflight
from custos.engines.nautilus.host import NtTradingNodeHost
from custos.engines.nautilus.platform_account_identity import PlatformExecutionProcessFence
from custos.engines.nautilus.production_handoff_chain import FinalizedSessionObservation
from custos.engines.nautilus.runtime_loader import NautilusRuntimeEntryPointLoaderV1
from custos.local.production_vault import session_address
from tests.test_runtime_handoff import (
    flat_witness,
    session_witness,
)

tests.__path__.append(str(Path(os.environ["PLAN43_NT_TEST_ROOT"]) / "tests"))
_execution = import_module("tests.unit.adapters.papertrade.test_execution_recovery")
_ExecutionHandler = _execution._ExecutionHandler
_ExecutionServer = _execution._ExecutionServer
_Scenario = _execution._Scenario
_until = _execution._until

daily_fixture_path = (
    Path(os.environ["PLAN43_NT_DAILY_TEST_ROOT"])
    / "tests/unit/adapters/papertrade/test_candidate_daily_node.py"
)
daily_spec = spec_from_file_location("plan43_daily_fixture", daily_fixture_path)
assert daily_spec is not None and daily_spec.loader is not None
daily_module = module_from_spec(daily_spec)
daily_spec.loader.exec_module(daily_module)
_DailyHandler, DAY_MS = daily_module._DailyHandler, daily_module.DAY_MS


class _WarmupExecutionHandler(_ExecutionHandler, _DailyHandler):
    def do_POST(self):
        scenario = self.server.scenario
        if self.path == "/plan43-fixture-control":
            token = getattr(self.server, "opening_control_token", None)
            if token is None or self.headers.get("X-Plan43-Fixture") != token:
                self.send_error(404)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            with scenario.lock:
                if body["action"] == "configure":
                    _configure_opening_scenario(scenario, **body["account"])
                elif body["action"] == "advance":
                    scenario.advance()
                else:
                    assert body["action"] == "snapshot"
                self.reply(
                    {
                        "wallet": scenario.wallet,
                        "history_requests": scenario.history_requests,
                        "posts": scenario.posts,
                        "ids": scenario.ids,
                    }
                )
            return
        if self.path.startswith("/intents/") and self.path.endswith("/cancel"):
            self.rfile.read(int(self.headers["Content-Length"]))
            intent = self.path.removeprefix("/intents/").removesuffix("/cancel")
            with scenario.lock:
                assert intent == scenario.ids["openPosition"]
                scenario.cancellations.append(intent)
            self.reply({"intentId": intent, "action": "openPosition", "state": "cancelled"})
            return
        with scenario.lock:
            block = scenario.cancel_coverage_block
        if self.path == "/rpc" and block is not None:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if request["method"] == "eth_getBlockByNumber":
                assert int(request["params"][0], 16) == block[0]
                result = {
                    "number": hex(block[0]),
                    "timestamp": hex(block[1]),
                    "hash": "0x" + "32" * 32,
                }
            else:
                assert request["method"] == "eth_getLogs"
                query = request["params"][0]
                with scenario.lock:
                    scenario.cancel_scans.append(
                        (
                            int(query["fromBlock"], 16),
                            int(query["toBlock"], 16),
                            tuple(query["topics"][3]),
                        )
                    )
                result = []
            self.reply({"jsonrpc": "2.0", "id": request["id"], "result": result})
            return
        if self.path == "/rpc" and getattr(scenario, "returned_local_active", False):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            request = json.loads(raw)
            if request["method"] == "eth_getBlockByNumber":
                with scenario.lock:
                    stamp = scenario.wallet["indexedThroughTimestamp"]
                self.reply(
                    {
                        "jsonrpc": "2.0",
                        "id": request["id"],
                        "result": {
                            "number": request["params"][0],
                            "timestamp": hex(stamp),
                            "hash": "0x" + "a1" * 32,
                        },
                    }
                )
                return
            original = self.rfile
            try:
                self.rfile = io.BytesIO(raw)
                return super().do_POST()
            finally:
                self.rfile = original
        super().do_POST()


def _configure_opening_scenario(scenario, *, wallet, session, expiry, signed_stop):
    with scenario.lock:
        scenario.wallet["address"] = wallet
        scenario.wallet["indexedThroughTimestamp"] = int(time.time())
        scenario.wallet["sessionKeys"] = [[session, str(expiry)]]
        if signed_stop:
            scenario.trading["minimumOpenNotionalRaw"] = str(500 * 10**18)


class _RemoteOpeningScenario:
    """Read the supervisor's fixture and advance its account during opening."""

    def __init__(self, origin, token):
        assert urlsplit(origin).hostname == "127.0.0.1" and origin.startswith("http://")
        self._origin = origin
        self._token = token

    def _call(self, action, **kwargs):
        request = Request(
            self._origin + "plan43-fixture-control",
            data=json.dumps({"action": action, **kwargs}).encode(),
            headers={"X-Plan43-Fixture": self._token},
            method="POST",
        )
        with urlopen(request, timeout=4) as response:
            return json.load(response)

    def configure(self, **account):
        self._call("configure", account=account)

    def advance(self):
        return self._call("advance")["wallet"]["indexedThroughBlock"]

    @property
    def wallet(self):
        return self._call("snapshot")["wallet"]

    @property
    def history_requests(self):
        return self._call("snapshot")["history_requests"]

    @property
    def posts(self):
        return self._call("snapshot")["posts"]

    @property
    def ids(self):
        return self._call("snapshot")["ids"]


@pytest.fixture
def execution_source():
    if os.environ.get("PLAN43_NATIVE_OPEN_CRASH_ROLE") == "opening":
        origin = os.environ["PLAN43_NATIVE_OPEN_CRASH_ORIGIN"]
        yield origin, _RemoteOpeningScenario(origin, os.environ["PLAN43_NATIVE_OPEN_CRASH_TOKEN"])
        return
    server = _ExecutionServer(("127.0.0.1", 0), _WarmupExecutionHandler)
    server.scenario = _Scenario()
    server.scenario.cancellations = []
    server.scenario.cancel_coverage_block = None
    server.scenario.cancel_scans = []
    server.wallet = server.scenario.wallet
    server.trading = server.scenario.trading
    server.history_requests = []
    server.damage = None
    server.closed = threading.Event()
    server.scenario.history_requests = server.history_requests
    if os.environ.get("PLAN43_NATIVE_OPEN_CRASH") == "1":
        server.opening_control_token = uuid4().hex
        server.scenario.opening_control_token = server.opening_control_token
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/", server.scenario
    finally:
        server.closed.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


real_time = time.time
now = int(real_time())


async def _kill_reconciled_stop_owner(tmp_path, *, origin, registry, handoff, account, stop_wire):
    worker = Path(__file__).with_name("plan43_papertrade_stop_crash_worker.py")
    ready = tmp_path / "recovery-owner-ready.json"
    output_path = tmp_path / "recovery-owner.log"
    with output_path.open("wb") as output:
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            str(worker),
            stdin=asyncio.subprocess.PIPE,
            stdout=output,
            stderr=asyncio.subprocess.STDOUT,
        )
    exited = asyncio.create_task(child.wait())
    try:
        child.stdin.write(
            json.dumps(
                {
                    "root": str(tmp_path),
                    "origin": origin,
                    "registry_id": str(registry.binding.registry_id),
                    "host_scope_id": str(registry.binding.host_scope_id),
                    "stop_wire": stop_wire.hex(),
                }
            ).encode()
        )
        await child.stdin.drain()
        child.stdin.close()
        await _until(ready.is_file, exited)
        assert not exited.done() and handoff.observe(account).lock_state == "held"
        proof = json.loads(ready.read_text())
    except (AssertionError, TimeoutError) as error:
        raise AssertionError(output_path.read_text(errors="replace")[-8000:]) from error
    finally:
        if child.returncode is None:
            child.kill()
        await asyncio.wait_for(exited, timeout=5)
    assert child.returncode == -signal.SIGKILL
    assert handoff.observe(account).lock_state == "free"
    return proof


@pytest.mark.asyncio
async def test_same_mode_broker_and_native_hold(execution_source, tmp_path, monkeypatch):
    from custos.cli._daemon import _recover_durable_commands, _runner_fact_authority
    from custos.core.local_runtime_state import RuntimeAuthorityRegistry
    from custos.core.runner_command_intake import (
        CommandDeliveryPolicy,
        CommandIntakeCoordinator,
        CrucibleRunnerCommandAuthenticator,
    )
    from custos.core.runner_command_runtime import RunnerCommandRuntimeCoordinator
    from custos.core.runner_fact import (
        RunnerCapabilityReceipt,
        RunnerFactIdentity,
        RunnerFactOutbox,
        RunnerStateAuthorityError,
        RunnerStateStore,
        capability_scope_binding_values,
        normalize_capability_scope_bindings,
        runner_fact_signing_preimage,
    )
    from custos.core.runtime_handoff import RuntimeHandoffRequest, SourceStopWitness
    from custos.core.runtime_handoff_commit import HandoffPreparedIdentity
    from tests.test_local_runtime_state import probe, stores
    from tests.test_runtime_authority import account as fixture_account

    stop_fixture = os.environ.get("PLAN43_NATIVE_STOP_FIXTURE")
    platform_ten = os.environ.get("PLAN43_NATIVE_PLATFORM_TEN") == "1"
    expected_profile = (
        "native-papertrade-darwin10-platform-v1"
        if platform_ten
        else "native-papertrade-darwin9-v1"
        if stop_fixture in {"cancel-covered", "recover"}
        else "native-papertrade-darwin8-v1"
    )
    recipe_path = (
        Path(__file__).resolve().parents[2]
        / "packaging/runtime-profiles"
        / f"{expected_profile}.json"
    )
    recipe = json.loads(recipe_path.read_bytes())
    assert nautilus_trader.__version__ == recipe["engine"]["version"]
    native_archive = Path(os.environ["PLAN43_NATIVE_WHEEL"])
    native_archive_sha = hashlib.sha256(native_archive.read_bytes()).hexdigest()
    assert native_archive_sha == recipe["engine"]["artifact_sha256"]
    assert ENGINE_PROFILE_ID == expected_profile
    for package in ("custos-strategy-toolkit", "custos-strategy-toolkit-nautilus"):
        assert version(package) == recipe["versions"][package]
    opening_crash = os.environ.get("PLAN43_NATIVE_OPEN_CRASH") == "1"
    if opening_crash and os.environ.get("PLAN43_NATIVE_OPEN_CRASH_ROLE") != "opening":
        from tests.integration.plan43_papertrade_open_crash_fixture import (
            recover_opening_after_sigkill,
        )

        await recover_opening_after_sigkill(
            execution_source, tmp_path, monkeypatch, native_archive_sha
        )
        return
    cfg = json.loads(os.environ["PLAN43_MODE_NATIVE_FIXTURE"])
    endpoint = urlsplit(cfg["url"])
    assert endpoint.scheme == "nats"
    broker_host = "127.0.0.1" if endpoint.hostname == "localhost" else endpoint.hostname
    assert ipaddress.ip_address(broker_host).is_loopback
    nc = await nats.connect(
        f"nats://{broker_host}:{endpoint.port}", connect_timeout=2, max_reconnect_attempts=0
    )
    js = nc.jetstream()

    async def receive(subject):
        async with asyncio.timeout(22):
            while True:
                try:
                    item = await js.get_last_msg("PLAN43_LIVE_OPENING_FIXTURE", subject)
                    assert item.subject == subject
                    return item.data
                except NotFoundError:
                    await asyncio.sleep(0.1)

    auth = CrucibleRunnerCommandAuthenticator(
        cfg["tenant_id"],
        UUID(cfg["runner_id"]),
        frozenset({"live"}),
        {
            "plan43-live-opening-fixture": Ed25519PublicKey.from_public_bytes(
                bytes.fromhex(cfg["control_key"])
            )
        },
    )
    startup = await receive(cfg["startup_subject"])
    verified = auth.verify(subject=cfg["startup_subject"], signed_envelope_bytes=startup)
    assert verified.command.is_papertrade_opening_start
    cmd = verified.command
    venue = cmd.deployment_spec["execution_config"]["nautilus_config"]["venue"]
    account = fixture_account(wallet_address=venue["wallet_address"])
    assert (account.chain_id, account.exchange) == (venue["chain_id"], venue["exchange"])

    manifest = cfg["capability_manifest"]
    bindings = normalize_capability_scope_bindings(manifest)
    receipt = {
        "tenant_id": cfg["tenant_id"],
        "runner_id": cfg["runner_id"],
        "schema_version": 1,
        "capability_version_id": cfg["capability_version_id"],
        "capability_version": cfg["capability_version"],
        "manifest_digest": cfg["manifest_digest"],
        "key_id": cfg["runner_key_id"],
        "key_version": 1,
        "algorithm": "ed25519",
        "public_key_digest": cfg["runner_key_sha256"],
        "binding_status": "validated",
        "binding_evidence_digest": cfg["binding_evidence_digest"],
        "capability_manifest": manifest,
        "scope_bindings": capability_scope_binding_values(bindings),
    }
    path = tmp_path / "verified-receipt.json"
    path.write_text(json.dumps(receipt))
    capability = RunnerCapabilityReceipt.load(path)
    identity = RunnerFactIdentity.from_private_bytes(bytes([93]) * 32, capability.key_id)
    assert hashlib.sha256(identity.public_key_bytes).hexdigest() == capability.public_key_digest
    state = RunnerStateStore(
        outbox=RunnerFactOutbox(tmp_path / "runner.sqlite3"),
        identity=identity,
        tenant_id=capability.tenant_id,
        runner_id=capability.runner_id,
        authority_resolver=partial(_runner_fact_authority, capability),
    )
    await state.record_desired_command(
        command=cmd,
        command_fingerprint=verified.command_fingerprint,
        verification_receipt=verified.verification_receipt,
    )
    print("Custos authenticated actual NATS startup and retained the MODE fingerprint", flush=True)

    # The earlier physical handoff and target session are isolated venue fixtures.
    # The committed target identity comes only from the consumed MODE command.
    shared_handoff = os.environ.get("PLAN43_NATIVE_HANDOFF_DIRECTORY")
    if shared_handoff is not None:
        handoff = RuntimeAuthorityRegistry.open(
            Path(shared_handoff) / "control", identity_probe=probe
        )
        committed = handoff.read_handoff_commit(account)
        assert committed.request.target_run_id == cmd.deployment_instance_id
        assert committed.prepared.deployment_spec_sha256 == cmd.deployment_spec_digest
    else:
        registry = RuntimeAuthorityRegistry.initialize(tmp_path / "control", identity_probe=probe)
        with registry.claim(
            account,
            run_id=uuid4(),
            permit_digest="a" * 64,
            expected_authorization_epoch=0,
            stores=stores(tmp_path / "source"),
        ) as lease:
            request = RuntimeHandoffRequest(
                transfer_id=uuid4(),
                control_registry_id=registry.registry_id,
                account_scope=account.scope_digest,
                source_run_id=lease.fence.run_id,
                source_control="local",
                source_epoch=1,
                target_run_id=cmd.deployment_instance_id,
                target_control="platform",
                target_descriptor_sha256="b" * 64,
            )
            selected = session_witness(lease)
            lease.record_source_session(selected)
            lease.begin_handoff_drain(request, freeze=lambda: None)
            lease.retire(
                handoff_stop=SourceStopWitness(
                    checkpoint=replace(selected, source_block=103, source_timestamp=205),
                    trading_covered_block=104,
                )
            )
        source = registry.read_handoff_source(account)
        with monkeypatch.context() as journal_clock:
            journal_clock.setattr("custos.core.local_runtime_state.time.time", lambda: 210)
            with registry.account_guard(account) as guard:
                guard.record_verified_flat(
                    source, registry.read(account), flat_witness(), maximum_age=15
                )
            prepared = HandoffPreparedIdentity(
                tenant_id=cmd.tenant_id,
                target_runner_id=cmd.runner_id,
                promotion_id=UUID(cmd.deployment_spec["promotion_id"]),
                deployment_spec_id=cmd.deployment_spec_id,
                deployment_spec_sha256=cmd.deployment_spec_digest,
                review_sha256="2" * 64,
                source_boundary_sha256=hashlib.sha256(
                    registry.read_handoff_source_boundary(account, source)
                ).hexdigest(),
                prepared_receipt_sha256="3" * 64,
                issued_at_unix=206,
                expires_at_unix=215,
            )
            with registry.account_guard(account) as guard:
                guard.commit_handoff(
                    guard.prepare_handoff(), prepared, flat_witness(), maximum_age=15
                )
        handoff = RuntimeAuthorityRegistry.open(registry.root, identity_probe=probe)
    papertrade_platform_credential = {
        "api_key": account.wallet_address,
        "api_secret": "0x" + "6" * 64,
        "scope_digest": cmd.deployment_spec["credential_scope"]["scope_digest"],
        "permission_scope": "trade_no_withdraw",
    }
    authority = EngineLifecycleAuthority.from_verified_command(verified)
    registry = PlatformProcessRegistry.initialize(tmp_path / "platform", host_scope_id=uuid4())
    registry.register_store(state)
    fence = PlatformExecutionProcessFence(registry, state)
    from decimal import Decimal

    from custos.core.execution_reservation_store import (
        PlatformOpeningGate,
        PlatformReservationStore,
    )
    from custos.core.fallback_breaker import FallbackBreaker, FallbackBreakerConfig
    from custos.core.order_reservation_boundary import RunnerReservationBoundary
    from custos.core.runner_fact import RunnerFactEmitter
    from custos.core.runner_fact_producer import (
        RunnerFactProductionLoop,
        observe_pending_opening_release,
    )
    from custos.engines.nautilus.native_opening_inventory import NativeRuntimeArtifactIdentity

    emitter = RunnerFactEmitter(state._outbox, state._identity, lambda: None)
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from custos.core.utc_time import render_utc
    from tests.test_runner_policy_runtime import _prior, _verified_policy

    policy_time = datetime.now(UTC).replace(microsecond=0)
    policy_key = Ed25519PrivateKey.from_private_bytes(bytes([89]) * 32)
    verified_policy = _verified_policy(
        policy_key,
        tenant_id=verified.command.tenant_id,
        runner_id=verified.command.runner_id,
        trading_mode="live",
        settlement_currency="USDC",
        max_order="500",
        max_total="2000",
        effective_at=render_utc(policy_time - timedelta(minutes=1)),
        expires_at=render_utc(policy_time + timedelta(hours=1)),
    )
    await state.record_verified_runner_safety_policy(verified_policy)
    policy_id = verified_policy.policy.policy_id
    boundary = RunnerReservationBoundary(
        store=PlatformReservationStore(
            state, deployment_instance_id=authority.deployment_instance_id
        ),
        runtime_id=authority.deployment_instance_id,
        policy_id=policy_id,
        fallback_breaker=FallbackBreaker(
            FallbackBreakerConfig(Decimal("2000"), Decimal("3"), policy_id=policy_id)
        ),
        trading_mode="live",
        platform_opening_gate=PlatformOpeningGate(state, authority),
    )
    recover_stop = stop_fixture == "recover"
    late_open_fill = recover_stop and os.environ.get("PLAN43_NATIVE_LATE_OPEN_FILL") == "1"
    legacy_booked_fill = recover_stop and os.environ.get("PLAN43_NATIVE_LEGACY_BOOKED_FILL") == "1"
    assert not (late_open_fill and legacy_booked_fill)

    from custos.core.credential_resolver import VaultRunnerCredentialResolverV1

    class FixtureVault:
        def decrypt(self, scope_id):
            assert scope_id == str(verified.command.to_runtime_spec().credential_scope.scope_id)
            return papertrade_platform_credential

    host = NtTradingNodeHost(
        state_store=state,
        tenant_id=verified.command.tenant_id,
        runner_id=str(verified.command.runner_id),
        runner_fact_emitter=emitter,
        capability_receipt=capability,
        runner_safety_boundary_factory=lambda spec: boundary,
        papertrade_stop_credential_resolver=(
            VaultRunnerCredentialResolverV1(FixtureVault()) if recover_stop else None
        ),
        platform_process_fence=fence,
        native_runtime_artifact_identity=NativeRuntimeArtifactIdentity(
            native_archive_sha, "0.64.0"
        ),
    )
    monkeypatch.setattr(opening.time, "time", real_time)
    origin, scenario = execution_source
    covered_cancel = stop_fixture == "cancel-covered"
    cancel_pending = covered_cancel or stop_fixture == "cancel"
    signed_stop = stop_fixture in {"1", "recover"} or cancel_pending
    stop_before_release = stop_fixture == "held"
    target = session_address(papertrade_platform_credential["api_secret"])
    expiry = (
        verified.command.deployment_spec["execution_config"]["nautilus_config"]["venue"][
            "execution_window"
        ]["exit_until"]
        + 3600
    )
    account_settings = dict(
        wallet=account.wallet_address, session=target, expiry=expiry, signed_stop=signed_stop
    )
    if opening_crash:
        scenario.configure(**account_settings)
    else:
        _configure_opening_scenario(scenario, **account_settings)

    execution_config = adapter.PapertradeExecutionClientConfig
    data_config = adapter.PapertradeDataClientConfig
    native_holds = []

    def captured_configuration(*args, **kwargs):
        hold = kwargs["execution_hold"]
        assert type(hold) is adapter.PapertradeExecutionHold
        native_holds.append(hold)
        return execution_config(*args, origin=origin, rpc_url=origin + "rpc", **kwargs)

    monkeypatch.setattr(adapter, "PapertradeExecutionClientConfig", captured_configuration)
    monkeypatch.setattr(
        adapter,
        "PapertradeDataClientConfig",
        lambda: data_config(
            origin=origin, rpc_url=origin + "rpc", reference_info_url=origin + "reference"
        ),
    )

    def public_wallet(address):
        with urlopen(origin + "state/user/live?wallet=" + address, timeout=3) as stream:
            assert stream.readline().startswith(b"event: wallet")
            return json.loads(stream.readline().removeprefix(b"data: "))

    async def chain(actual, source, block, stamp, age, *, target_session):
        assert actual == account and target_session == target
        assert handoff.observe(account).lock_state == "held"
        return FinalizedSessionObservation(
            scenario.wallet["indexedThroughBlock"] - 1,
            "0x" + "f" * 64,
            scenario.wallet["indexedThroughTimestamp"] - 1,
            True,
            expiry,
        )

    async def open_preparation(actual_authority):
        assert actual_authority == authority
        return opening.PapertradeClosedOpening(registry, state, handoff, authority)

    flow = []
    observe = opening.PapertradeClosedOpening.observe

    async def record_observation(prepared, **kwargs):
        assert flow and flow[0] == "strategy"
        assert kwargs == {"keep_running": True}
        try:
            result = await observe(prepared, **kwargs)
        except (ValueError, OSError) as error:
            print("held opening observation failure:", type(error).__name__, str(error))
            raise
        assert result.settlement_cash.amount == "1000"
        flow.append("native_reconciled")
        return result

    monkeypatch.setattr(production_preflight, "_public_wallet", public_wallet)
    monkeypatch.setattr(opening, "_observe_chain", chain)
    monkeypatch.setattr(fence, "open_papertrade_preparation", open_preparation)
    monkeypatch.setattr(opening.PapertradeClosedOpening, "observe", record_observation)

    materials = Path(os.environ["PLAN43_FIXED_STRATEGY_MATERIALS"])
    wheel = materials / "strategy.whl"
    ref = StrategyArtifactRefV1.model_validate_json(
        (materials / "strategy-artifact-ref-v1.json").read_bytes()
    )
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() == ref.artifact_sha256
    assert cmd.strategy_artifact_digest == ref.artifact_sha256
    manifest_sha = hashlib.sha256(
        (materials / "strategy-manifest-v1.json").read_bytes()
    ).hexdigest()
    assert cmd.artifact_source.snapshot.manifest_digest == ref.manifest_sha256 == manifest_sha
    effective = Path(os.environ["PLAN43_FIXED_EFFECTIVE_CONFIG"]).read_bytes()
    effective_digest = hashlib.sha256(effective).hexdigest()
    assert effective_digest == os.environ["PLAN43_FIXED_EFFECTIVE_CONFIG_SHA256"]
    material = prepare_local_strategy_material(
        wheel_path=wheel,
        manifest_bytes=(materials / "strategy-manifest-v1.json").read_bytes(),
        artifact_ref=ref,
        release_bom_bytes=(materials / "strategy-release-bom-v1.json").read_bytes(),
        quarantine_parent=tmp_path,
        limits=ArchiveLimitsV1(),
    )
    assert material.manifest.catalog_alias == "supertrend_decay"
    assert material.manifest.trading_scope.pairs == ("BTC-USD-PERP",)
    assert material.manifest.trading_scope.leverage == 5
    signed_spec = verified.command.to_runtime_spec().model_dump(mode="python")

    def load_strategy():
        result = NautilusRuntimeEntryPointLoaderV1().load(
            activation_root=material.quarantine.root,
            entry_point=material.quarantine.verified_entry_point,
            effective_config=parse_and_freeze_json_object(effective),
            execution_context=StrategyExecutionContextV1(
                engine="nautilus",
                trading_mode="live",
                deployment_instance_id=authority.deployment_instance_id,
                deployment_spec_id=authority.deployment_spec_id,
                deployment_spec_digest=authority.deployment_spec_digest,
                generation=authority.generation,
                effective_config_digest=effective_digest,
            ),
        )
        assert type(result.config.oms_type) is OmsType and result.config.oms_type == OmsType.HEDGING
        assert tuple(result.config.trading.pairs) == ("BTC-USD-PERP",)
        assert result.config.trading.leverage == 5
        assert tuple(map(str, result.config.external_order_instrument_ids)) == (
            "BTC-USD-PERP.PAPERTRADE",
        )
        return result

    ready_file = tmp_path / "strategy-ready"
    monkeypatch.setenv("STRATEGY_READY_FILE", str(ready_file))
    selected_strategies = []

    def create_strategy():
        assert handoff.observe(account).lock_state == "held"
        assert state.load_opening_gate_state_sync(authority) == "awaiting_release"
        actual = provider.create_strategy()
        selected_strategies.append(actual)
        flow.append("strategy")
        return actual

    stop_coordinator = None
    stop_subscription = None
    try:
        provider = ActivatedStrategyProviderV1(load_strategy(), load_strategy)
        artifact = SimpleNamespace(
            activation_id="fixed-isolated-verified-wheel", create_strategy=create_strategy
        )
        assert host.supports_venue("papertrade", "live")
        instance = await host.deploy(signed_spec, papertrade_platform_credential, artifact)
        ready = await host.wait_ready(authority, timeout_secs=20)
        assert ready.checks.ready
        runtime = host._active_nodes[instance]
        original_node_task = runtime.task
        assert not runtime.task.done() and flow == ["strategy", "native_reconciled"]
        assert handoff.observe(account).lock_state == "held"
        assert state.load_opening_gate_state_sync(authority) == "awaiting_release"
        assert (
            boundary.platform_opening_gate._process_lease is host._platform_process_leases[instance]
        )
        strategy = selected_strategies[0]
        assert runtime.strategies == (strategy,) and strategy.is_ready()
        assert strategy._indicators["BTC-USD-PERP"].initialized and ready_file.exists()
        assert strategy.config.parameters.decay_enabled is False
        assert len(scenario.history_requests) == 1
        request = scenario.history_requests[0]
        assert request["endTime"] + 1 - request["startTime"] == 2000 * DAY_MS
        (deployment,) = host.runner_fact_deployments()
        loop = RunnerFactProductionLoop(
            host=host,
            emitter=emitter,
            snapshot_interval_secs=10,
            period_secs=60,
            period_retry_secs=1,
            opening_release_observer=partial(
                observe_pending_opening_release,
                host=host,
                state_store=state,
                authenticator=auth,
                manifest=manifest,
            ),
        )

        async def collect():
            _, pending = await host.runner_fact_opening_snapshot(instance)
            assert pending["reasons"] == ["observation_pending"]
            await host._opening_fact_reads[instance][1]

        async def publish_one(seq):
            (packet,) = await state._outbox.pending()
            assert packet.subject == cfg["facts_subject"]
            ack = await js.publish(
                packet.subject, packet.payload, headers={"Nats-Msg-Id": str(packet.batch_id)}
            )
            assert ack.seq == seq
            await state._outbox.commit_puback(
                packet.batch_id,
                broker_stream=ack.stream,
                broker_sequence=ack.seq,
                broker_domain=ack.domain or None,
                duplicate=bool(ack.duplicate),
            )

        await collect()
        initial = await loop._emit_observability(deployment)
        assert initial is not None and initial.native is not None
        assert initial.currency == "USDC" and initial.native.equity == Decimal("1000")
        first_capture = initial.inventory["native_capture"]
        token = initial.token
        await publish_one(1)
        print("Held fixed Native node sent complete cash observation via NATS", flush=True)

        release_wire = await receive(cfg["release_subject"])
        release = auth.verify_opening_release(
            subject=cfg["release_subject"], signed_envelope_bytes=release_wire
        )
        assert (
            await state.record_opening_release(
                auth, subject=cfg["release_subject"], signed_envelope=release_wire
            )
            == "recorded"
        )

        async def advance_account():
            if opening_crash:
                next_block = scenario.advance()
            else:
                with scenario.lock:
                    scenario.advance()
                    next_block = scenario.wallet["indexedThroughBlock"]
            held = host._papertrade_runtimes[instance]
            probe = held._prepared[2]

            def advanced():
                try:
                    return (
                        json.loads(probe.account_observation_json())["source_block"] >= next_block
                    )
                except ValueError:
                    return False

            await _until(advanced, runtime.task)

        async def refresh_after(timestamp):
            cutoff = datetime.fromisoformat(timestamp).timestamp()
            delay = math.ceil(cutoff) + 1 - real_time()
            if delay > 0:
                await asyncio.sleep(delay)
            await advance_account()
            await collect()
            return await host.runner_fact_opening_bundle(instance, deployment.currency)

        observation = await refresh_after(release.command.issued_at)
        assert observation.native is not None
        assert observation.token == token and host._active_nodes[instance] is runtime
        renewed = observation.inventory["native_capture"]
        assert renewed["native_block"] > first_capture["native_block"]
        assert renewed["native_journal_id"] == first_capture["native_journal_id"]
        await observe_pending_opening_release(
            deployment,
            observation,
            host=host,
            state_store=state,
            authenticator=auth,
            manifest=manifest,
        )
        lease = host._platform_process_leases[instance]
        assert state.load_opening_gate_state_sync(authority, lease) == "released"
        with state._outbox._connect() as connection:
            row = connection.execute(
                "SELECT owner_id,process_epoch,released_from.release_id FROM runner_opening_permissions AS released_from"
            ).fetchone()
            assert tuple(row) == (
                str(lease.owner_id),
                lease.process_epoch,
                release.command.release_id,
            )
        assert scenario.posts == [] and len(native_holds) == 1 and not runtime.task.done()
        release_native = os.environ.get("PLAN43_NATIVE_RELEASE_FIXTURE") == "1"
        if release_native:
            await collect()
            awaiting_confirmation = await host.runner_fact_opening_bundle(
                instance, deployment.currency
            )
            assert awaiting_confirmation.native is not None
            assert awaiting_confirmation.trading_gate == "awaiting_release"
            await loop._opening_release_observer(deployment, awaiting_confirmation)
            assert not await host.release_confirmed_papertrade(awaiting_confirmation, auth)
            assert not host._papertrade_runtimes[instance].execution_released
        await publish_one(2)
        from custos.core.runner_command_intake import VerifiedOpeningConfirmation
        from custos.core.runner_fact import RunnerStateAuthorityError
        from tests.test_runner_opening_release_command import signed

        subject = cfg["release_subject"]
        async with asyncio.timeout(22):
            while True:
                confirmation_wire = await receive(subject)
                accepted = auth.verify_opening_control(
                    subject=subject, signed_envelope_bytes=confirmation_wire
                )
                if isinstance(accepted, VerifiedOpeningConfirmation):
                    break
                await asyncio.sleep(0.1)
        assert accepted.confirmation.release_id == release.command.release_id

        changed = json.loads(accepted.exact_signed_event_bytes)
        changed["payload"]["ack_envelope_digest"] = "0" * 64
        changed_wire = signed(
            subject,
            changed,
            Ed25519PrivateKey.from_private_bytes(bytes([88]) * 32),
            "plan43-live-opening-fixture",
        )
        with pytest.raises(RunnerStateAuthorityError, match="exact local ACK"):
            await state.record_opening_release(auth, subject=subject, signed_envelope=changed_wire)
        from custos.core.nats_client import CrucibleNatsClient
        from custos.core.runner_control_consumer import RunnerControlConsumerV1

        mode_binding = dict(tenant_id=cfg["tenant_id"], runner_id=UUID(cfg["runner_id"]))
        client = CrucibleNatsClient(
            connection_profile=SimpleNamespace(
                **mode_binding,
                trading_mode="live",
                durable_config={"filter_subjects": [cfg["startup_subject"], "unused", subject]},
                assert_active=lambda: None,
            ),
            tenant_id=cfg["tenant_id"],
            runner_id=cfg["runner_id"],
            machine_credential=SimpleNamespace(**mode_binding, assert_active=lambda: None),
        )
        consumer = RunnerControlConsumerV1(
            command_runtime=None,
            policy_authenticator=None,
            state_store=state,
            opening_release_authenticator=auth,
        )
        subscriber = await js.pull_subscribe(subject, stream="PLAN43_LIVE_OPENING_FIXTURE")
        try:
            commands = await subscriber.fetch(2, timeout=4)
            assert [message.data for message in commands] == [release_wire, confirmation_wire]
            for message in commands:
                await consumer._process_opening_release(client, message)
        finally:
            await subscriber.unsubscribe()
        assert (
            await state.record_opening_release(
                auth, subject=subject, signed_envelope=confirmation_wire
            )
            == "replayed"
        )
        with state._outbox._connect() as connection:
            owner = connection.execute(
                "SELECT owner_id,process_epoch,signed_envelope FROM runner_opening_confirmations"
            ).fetchone()
            assert tuple(owner) == (str(lease.owner_id), lease.process_epoch, confirmation_wire)
        assert scenario.posts == []
        print(
            "Original held process durably bound the signed MODE confirmation to its ACK",
            flush=True,
        )
        print(
            "Same Native node and journal committed its signed MODE ACK and obtained NATS PubAck",
            flush=True,
        )

        async def receive_stop():
            from custos.core.engine_lifecycle import EngineLifecycleSupervisor

            await nc.publish(f"plan43.fixture.stop-ready.{instance}", b"ready")
            await nc.flush()
            async with asyncio.timeout(18):
                while True:
                    stop_wire = await receive(cfg["startup_subject"])
                    stop = auth.verify(
                        subject=cfg["startup_subject"],
                        signed_envelope_bytes=stop_wire,
                    )
                    if stop.command.lifecycle_state == "stopped":
                        break
                    await asyncio.sleep(0.1)
            assert stop.command.generation == authority.generation + 1
            await state.record_desired_command(
                command=stop.command,
                command_fingerprint=stop.command_fingerprint,
                verification_receipt=stop.verification_receipt,
            )
            with pytest.raises(PlatformFenceError, match="platform_desired_not_running"):
                lease.assert_current()
            supervisor = EngineLifecycleSupervisor(
                engine=host,
                state_store=state,
                artifact_capability=SimpleNamespace(ready=True),
            )
            return supervisor, stop, stop_wire

        def command_coordinator(supervisor):
            policy = CommandDeliveryPolicy(
                max_deliver=2,
                quarantine_after_deliveries=2,
                backoff_seconds=(0.1,),
                in_progress_interval_seconds=0.01,
            )
            return RunnerCommandRuntimeCoordinator(
                intake=CommandIntakeCoordinator(
                    authenticator=auth, durability=state, policy=policy
                ),
                durability=state,
                release_resolver=None,
                artifact_runtime=None,
                entry_point_loader=None,
                credential_resolver=None,
                engine_lifecycle=supervisor,
                delivery_policy=policy,
                capability_binding=lambda _: None,
                node_capacity=host,
            )

        if stop_before_release:
            assert release_native
            fresh = await refresh_after(accepted.confirmation.confirmed_at)
            assert fresh.native is not None and fresh.trading_gate == "awaiting_release"
            supervisor, stop, _ = await receive_stop()
            assert (
                await state.record_opening_release(
                    auth, subject=subject, signed_envelope=confirmation_wire
                )
                == "replayed"
            )
            await loop._opening_release_observer(deployment, fresh)
            assert not host._papertrade_runtimes[instance].execution_released
            assert scenario.posts == [] and handoff.observe(account).lock_state == "held"
            await supervisor.apply_non_running(
                delivery_id="plan43-held-signed-stop-fixture",
                verified=stop,
            )
            print(
                "A signed STOP rejected the retained confirmation and released the held lock",
                flush=True,
            )
        elif release_native:
            with pytest.raises(RunnerStateAuthorityError, match="fresh matching held cash"):
                await host.release_confirmed_papertrade(awaiting_confirmation, auth)
            fresh = await refresh_after(accepted.confirmation.confirmed_at)
            from custos.core.runner_fact_producer import RunnerFactObservationRetired

            with monkeypatch.context() as foreign_store:
                foreign_store.setattr(host, "_state_store", object())
                with pytest.raises(RunnerFactObservationRetired, match="release source changed"):
                    await host.release_confirmed_papertrade(fresh, auth)
            daemon_stop = asyncio.Event()
            watch = asyncio.create_task(loop.run_observability(daemon_stop))
            try:
                await _until(lambda: host._papertrade_runtimes[instance].execution_released, watch)
            finally:
                daemon_stop.set()
                await asyncio.wait_for(watch, timeout=3)
            assert not await host.release_confirmed_papertrade(fresh, auth)
            assert host._active_nodes[instance] is runtime and not runtime.task.done()
            assert host._platform_process_leases[instance] is lease
            assert host._papertrade_runtimes[instance].execution_released
            with pytest.raises(ValueError, match="unreleased"):
                native_holds[0].release()
            gate, inventory = await host.runner_fact_opening_snapshot(instance)
            assert gate == "released" and not inventory["inventory_complete"]
            assert instance not in host._opening_fact_reads
            print(
                "Daemon observability released the original MODE-confirmed Native hold once",
                flush=True,
            )
        if signed_stop:
            from nautilus_trader.model import (
                AccountId,
                ClientId,
                InstrumentId,
                OrderSide,
                OrderStatus,
                Quantity,
                TimeInForce,
            )

            from custos.core.runtime_authority import RuntimeAuthorityError

            assert release_native and endpoint.hostname in {"127.0.0.1", "localhost"}

            def buy():
                return strategy.order_factory.market(
                    InstrumentId.from_str("BTC-USD-PERP.PAPERTRADE"),
                    OrderSide.BUY,
                    Quantity.from_str("500"),
                    quote_quantity=True,
                    time_in_force=TimeInForce.GTC,
                )

            held = host._papertrade_runtimes[instance]
            expiry = held._read_account().source_timestamp + opening._MAXIMUM_ACCOUNT_AGE
            await asyncio.sleep(max(0, expiry - real_time() + 0.05))
            stale_order = buy()
            assert strategy.submit_order(stale_order, client_id=ClientId("PAPERTRADE")) is False
            assert runtime.cache.order(stale_order.client_order_id) is None and not scenario.posts
            await advance_account()
            await _until(
                lambda: (
                    runtime.cache.account(AccountId("PAPERTRADE-001")).last_event.ts_event
                    >= scenario.wallet["indexedThroughTimestamp"] * 10**9
                ),
                runtime.task,
            )
            rolled_back = buy()
            connect = state._outbox._connect

            class FailReservationCommit:
                def __init__(self, connection):
                    self._connection = connection

                def __getattr__(self, name):
                    return getattr(self._connection, name)

                def commit(self):
                    row = self._connection.execute(
                        "SELECT state FROM order_reservation WHERE client_order_id=?",
                        (str(rolled_back.client_order_id),),
                    ).fetchone()
                    if row is not None and row["state"] == "reserved":
                        raise sqlite3.OperationalError(
                            "injected Papertrade reservation commit failure"
                        )
                    return self._connection.commit()

            with monkeypatch.context() as fault:
                fault.setattr(state._outbox, "_connect", lambda: FailReservationCommit(connect()))
                with pytest.raises(sqlite3.OperationalError, match="reservation commit failure"):
                    strategy.submit_order(rolled_back, client_id=ClientId("PAPERTRADE"))
            await asyncio.sleep(0.15)
            assert not state.has_order_reservation_sync(
                authority.deployment_instance_id, str(rolled_back.client_order_id)
            )
            assert runtime.cache.order(rolled_back.client_order_id) is None and not scenario.posts
            opening_order = buy()
            original_order_id = str(opening_order.client_order_id)

            def is_original_fill(facts):
                return any(
                    fact.get("client_order_id") == original_order_id
                    and fact["kind"] == "execution_fill"
                    for fact in facts
                )

            def recovered_fill_packets():
                matches = []
                for packet in state._outbox._pending(256):
                    envelope = json.loads(packet.payload)
                    if is_original_fill(envelope["facts"]):
                        matches.append((packet, envelope))
                return matches

            if legacy_booked_fill:
                emit = emitter.emit_sync
                signer_available = False

                def temporarily_unavailable_signer(fact_authority, facts):
                    facts = tuple(facts)
                    if not signer_available and is_original_fill(facts):
                        raise RuntimeError("fixture signing unavailable for the original opening")
                    return emit(fact_authority, facts)

                monkeypatch.setattr(emitter, "emit_sync", temporarily_unavailable_signer)
            crash_outcome = os.environ.get("PLAN43_NATIVE_OPEN_CRASH_OUTCOME")
            before_native = opening_crash and crash_outcome in {"queued", "attempted"}
            if before_native:
                committed = asyncio.Event()
                defer = boundary.platform_opening_gate.defer_dispatch_until_commit

                def park_before_dispatch(_callback, *, client_order_id):
                    def checkpoint():
                        if crash_outcome == "attempted":
                            gate = boundary.platform_opening_gate
                            intent = SimpleNamespace(
                                order=opening_order, position_id=None, params=None
                            )
                            assert gate.begin_papertrade_dispatch(client_order_id, intent)
                            assert not gate.begin_papertrade_dispatch(client_order_id, intent)
                        committed.set()

                    defer(checkpoint, client_order_id=client_order_id)

                with monkeypatch.context() as before_dispatch:
                    before_dispatch.setattr(
                        boundary.platform_opening_gate,
                        "defer_dispatch_until_commit",
                        park_before_dispatch,
                    )
                    assert (
                        strategy.submit_order(opening_order, client_id=ClientId("PAPERTRADE"))
                        is True
                    )
                await asyncio.wait_for(committed.wait(), timeout=3)
                assert scenario.posts == []
            else:
                assert (
                    strategy.submit_order(opening_order, client_id=ClientId("PAPERTRADE")) is True
                )
                await _until(lambda: scenario.ids.get("openPosition"), runtime.task)
                print(
                    "The signed risk boundary rejected stale cash and admitted a reconciled Native order",
                    flush=True,
                )
                assert scenario.posts[0]["signed"]["size"] == str(100 * 10**18)
                assert scenario.posts[0]["signed"]["leverage"] == "5"
            if opening_crash:
                reservation = state.load_order_reservation_sync(
                    authority.deployment_instance_id, original_order_id
                )
                assert reservation.reserved_notional == 500 and reservation.filled_quantity == 0
                assert not runtime.cache.positions_open()
                journal = lease._papertrade_journal
                evidence = json.loads(held._prepared[2].order_evidence_json(original_order_id))
                if before_native:
                    assert evidence["kind"] == "missing"
                    intent_id = None
                else:
                    assert evidence["kind"] == "unproven"
                    intent_id = evidence["binding"]["intent_id"]
                    assert intent_id == scenario.ids["openPosition"]
                with state._outbox._connect() as connection:
                    phase = connection.execute(
                        "SELECT phase FROM runner_papertrade_opening_dispatch "
                        "WHERE instance_id=? AND client_order_id=?",
                        (instance, original_order_id),
                    ).fetchone()[0]
                    send = connection.execute(
                        "SELECT receipt_json FROM runner_papertrade_native_send "
                        "WHERE instance_id=? AND client_order_id=?",
                        (instance, original_order_id),
                    ).fetchone()
                assert phase == ("queued" if crash_outcome == "queued" else "attempted")
                if platform_ten and crash_outcome != "queued":
                    assert send is not None
                    if before_native:
                        assert send["receipt_json"] is None
                    else:
                        assert json.loads(send["receipt_json"])["intent_id"] == intent_id
                else:
                    assert send is None
                if crash_outcome == "attempted":
                    with (
                        state._outbox._connect() as connection,
                        pytest.raises(
                            sqlite3.IntegrityError, match="dispatch history is immutable"
                        ),
                    ):
                        connection.execute(
                            "UPDATE runner_papertrade_opening_dispatch SET phase='queued' "
                            "WHERE instance_id=? AND client_order_id=?",
                            (instance, original_order_id),
                        )
                ready = Path(os.environ["PLAN43_NATIVE_OPEN_CRASH_READY"])
                temporary = ready.with_suffix(".tmp")
                temporary.write_text(
                    json.dumps(
                        {
                            "root": str(tmp_path),
                            "registry_id": str(registry.binding.registry_id),
                            "host_scope_id": str(registry.binding.host_scope_id),
                            "owner_id": str(lease.owner_id),
                            "owner_epoch": lease.process_epoch,
                            "journal_id": str(journal.journal_id),
                            "strategy_id": lease.papertrade_native_strategy_id,
                            "order_id": original_order_id,
                            "intent_id": intent_id,
                            "instance_id": instance,
                            "wallet": account.wallet_address,
                        }
                    )
                )
                temporary.replace(ready)
                await asyncio.Event().wait()
            if cancel_pending:
                pending_intent = scenario.ids["openPosition"]
                with scenario.lock:
                    scenario.advance()
                    scenario.wallet["operations"] = [
                        [pending_intent, "openPosition", *([None] * 8)]
                    ]
                await _until(
                    lambda: (
                        runtime.cache.order(opening_order.client_order_id).status
                        == OrderStatus.ACCEPTED
                        and held._read_account().reconciliation_complete
                        and pending_intent in held._read_account().venue_operation_intent_ids
                    ),
                    runtime.task,
                )
                assert not runtime.cache.positions_open()
                with pytest.raises(RuntimeAuthorityError, match="requires its signed STOP"):
                    await host.stop(instance)
                assert not scenario.cancellations and handoff.observe(account).lock_state == "held"
                supervisor, stop, _ = await receive_stop()
                if covered_cancel:
                    from nats.js.api import ConsumerConfig, DeliverPolicy

                    from custos.core.runner_command_runtime import RunnerCommandRuntimeStatus
                    from custos.core.runner_control_consumer import JetStreamCommandDelivery

                    stop_coordinator = command_coordinator(supervisor)
                    stop_subscription = await js.pull_subscribe(
                        cfg["startup_subject"],
                        stream="PLAN43_LIVE_OPENING_FIXTURE",
                        config=ConsumerConfig(deliver_policy=DeliverPolicy.LAST, max_deliver=2),
                    )
                    (message,) = await stop_subscription.fetch(1, timeout=4)
                    assert (
                        auth.verify(
                            subject=message.subject, signed_envelope_bytes=message.data
                        ).command_fingerprint
                        == stop.command_fingerprint
                    )
                    stopping = asyncio.create_task(
                        stop_coordinator.process(JetStreamCommandDelivery(message))
                    )
                else:
                    stopping = asyncio.create_task(
                        supervisor.apply_non_running(
                            delivery_id="plan43-cancel-signed-stop-fixture", verified=stop
                        )
                    )
                try:
                    await _until(lambda: scenario.cancellations or stopping.done(), runtime.task)
                    if stopping.done():
                        await stopping
                    assert scenario.cancellations == [pending_intent]
                    if covered_cancel:
                        decision = await asyncio.wait_for(stopping, timeout=9)
                        assert (
                            decision.status
                            == RunnerCommandRuntimeStatus.DEFERRED_AWAITING_STOP_EVIDENCE
                        )
                        assert stop_coordinator.recovery_in_progress(
                            stop.command.deployment_instance_id
                        )
                        await nc.flush()
                        assert (await stop_subscription.consumer_info()).num_ack_pending == 0
                        assert (
                            await state.load_engine_lifecycle_state(stop)
                        ).desired_status == "recorded"
                    else:
                        with pytest.raises(
                            RuntimeAuthorityError, match="could not confirm a flat account"
                        ):
                            await asyncio.wait_for(stopping, timeout=9)
                    assert handoff.observe(account).lock_state == "held" and not runtime.task.done()
                    reserved = state.load_order_reservation_sync(
                        authority.deployment_instance_id, str(opening_order.client_order_id)
                    )
                    assert reserved.state == "reserved" and reserved.reserved_notional == 500
                    with scenario.lock:
                        scenario.advance()
                        scenario.wallet["operations"] = []
                        scenario.wallet["intentOutcomes"] = [[pending_intent, "cancelled"]]
                        early_block = scenario.wallet["indexedThroughBlock"]
                    if covered_cancel:
                        await _until(
                            lambda: held._read_account().source_block >= early_block,
                            runtime.task,
                        )
                    else:
                        # The fixed engine reports the cancel, but its journal has not
                        # sealed proof of no fill. Neither report is a flat receipt.
                        with pytest.raises(
                            RuntimeAuthorityError, match="could not confirm a flat account"
                        ):
                            await supervisor.apply_non_running(
                                delivery_id="plan43-cancel-signed-stop-fixture", verified=stop
                            )
                    assert scenario.cancellations == [pending_intent]
                    assert (
                        str(opening_order.client_order_id)
                        in held._read_account().pending_client_order_ids
                    )
                    assert handoff.observe(account).lock_state == "held" and not runtime.task.done()
                    reservation = state.load_order_reservation_sync(
                        authority.deployment_instance_id, str(opening_order.client_order_id)
                    )
                    if covered_cancel:
                        assert (
                            reservation.state == "reserved" and reservation.reserved_notional == 500
                        )
                    else:
                        assert (
                            runtime.cache.order(opening_order.client_order_id).status
                            == OrderStatus.CANCELED
                        )
                        assert (
                            reservation.state == "released" and reservation.reserved_notional == 0
                        )
                finally:
                    if not stopping.done():
                        stopping.cancel()
                        await asyncio.gather(stopping, return_exceptions=True)
                if covered_cancel:
                    signed_deadline = int(scenario.posts[0]["signed"]["deadline"])
                    covered_at = signed_deadline + 1
                    probe = held._prepared[2]
                    with scenario.lock:
                        scenario.advance()
                        scenario.wallet["indexedThroughTimestamp"] = covered_at
                        scenario.cancel_coverage_block = (
                            scenario.wallet["indexedThroughBlock"],
                            covered_at,
                        )

                    def covered_order():
                        evidence = json.loads(
                            probe.order_evidence_json(str(opening_order.client_order_id))
                        )
                        return evidence if evidence["kind"] == "proven_no_fill" else None

                    await _until(covered_order, runtime.task)
                    proof = covered_order()["proof"]["source"]
                    assert proof["kind"] == "canceled_with_coverage"
                    assert proof["coverage"]["deadline"] == signed_deadline
                    assert proof["coverage"]["block_timestamp"] == covered_at
                    block = scenario.cancel_coverage_block[0]
                    assert proof["coverage"]["coverage_block"] == block
                    assert proof["coverage"]["account_block"] == block
                    assert proof["coverage"]["scanned_through"] >= block
                    assert any(
                        start <= block <= finish and pending_intent in intents
                        for start, finish, intents in scenario.cancel_scans
                    )
                    # After Native has sealed its proof, the Host wall clock follows
                    # the isolated venue timeline. The monotonic clock stays real.
                    with monkeypatch.context() as time_scope:
                        time_scope.setattr(
                            opening,
                            "time",
                            SimpleNamespace(
                                time=lambda: covered_at + 0.1, monotonic=time.monotonic
                            ),
                        )
                        await asyncio.wait_for(stop_coordinator.recoveries_settled(), timeout=10)
                    assert (
                        await state.load_engine_lifecycle_state(stop)
                    ).desired_status == "applied"
                    assert scenario.cancellations == [pending_intent] and runtime.task.done()
                    released = state.load_order_reservation_sync(
                        authority.deployment_instance_id, str(opening_order.client_order_id)
                    )
                    assert released.state == "released" and released.reserved_notional == 0
                    print(
                        "Background signed STOP applied after covered Native cancellation and released its lock",
                        flush=True,
                    )
                else:
                    print(
                        "Signed STOP canceled the original open and retained the lock without journal proof",
                        flush=True,
                    )
                    # Tear down the isolated fixture after recording the retained lock.
                    runtime.handle.stop()
                    await asyncio.wait_for(asyncio.shield(runtime.task), timeout=5)
                    from custos.core.engine_protocol import EngineDependencyUnavailable

                    recovery = state.papertrade_stop_recovery_snapshot(stop)
                    assert recovery is not None
                    assert recovery.context.binding_bytes == lease._account.context.binding_bytes
                    assert recovery.current_owner_id == lease.owner_id
                    with pytest.raises(
                        EngineDependencyUnavailable, match="requires original journal recovery"
                    ):
                        await host.stop_at_signed_boundary(stop)
                    original = lease._papertrade_journal
                    assert original.journal_id is not None
                    with pytest.raises(
                        PlatformFenceError, match="platform_storage_binding_differs"
                    ):
                        registry.claim_papertrade_stop_recovery(
                            state, stop, handoff_registry=handoff, session_address="0x" + "9" * 40
                        )
                    original_file = original.path.with_suffix(".saved")
                    original.path.rename(original_file)
                    try:
                        original.path.touch(mode=0o600, exist_ok=False)
                        with pytest.raises(PlatformFenceError, match="platform_storage_replaced"):
                            registry.claim_papertrade_stop_recovery(
                                state, stop, handoff_registry=handoff, session_address=target
                            )
                    finally:
                        original_file.replace(original.path)

                    def fail_recovery_binding(*args, **kwargs):
                        assert kwargs["recovery_stop"] is stop
                        assert handoff.observe(account).lock_state == "held"
                        raise RuntimeError("fixture interrupted before recovery mirror")

                    with monkeypatch.context() as interrupt:
                        interrupt.setattr(
                            state, "_record_platform_process_binding", fail_recovery_binding
                        )
                        with pytest.raises(
                            RuntimeError, match="interrupted before recovery mirror"
                        ):
                            registry.claim_papertrade_stop_recovery(
                                state, stop, handoff_registry=handoff, session_address=target
                            )
                    assert handoff.observe(account).lock_state == "free"
                    assert (
                        state.papertrade_stop_recovery_snapshot(stop).current_owner_id
                        == lease.owner_id
                    )
                    recovered, journal = registry.claim_papertrade_stop_recovery(
                        state, stop, handoff_registry=handoff, session_address=target
                    )
                    try:
                        assert recovered.owner_id != lease.owner_id
                        assert recovered.process_epoch > lease.process_epoch + 1
                        assert journal == original
                        assert journal.native_open_args == {
                            "journal_mode": "recover_existing",
                            "expected_journal_id": str(original.journal_id),
                            "minimum_journal_revision": original.minimum_revision,
                        }
                        with pytest.raises(PlatformFenceError, match="platform_desired"):
                            recovered.assert_current()
                        with recovered.papertrade_stop_action(stop):
                            assert handoff.observe(account).lock_state == "held"
                        with pytest.raises(PlatformFenceError, match="platform_account_occupied"):
                            registry.claim_papertrade_stop_recovery(
                                state, stop, handoff_registry=handoff, session_address=target
                            )
                    finally:
                        recovered.close()
                    assert handoff.observe(account).lock_state == "free"
                    from custos.contracts.crucible_runner_command import (
                        canonical_deployment_spec_digest,
                    )

                    changed_stop = json.loads(stop.command.exact_signed_event_bytes)
                    replacement = changed_stop["payload"]
                    replacement["generation"] += 1
                    changed_stop["aggregate_version"] = replacement["generation"]
                    changed_stop["event_id"] = str(uuid4())
                    replacement["deployment_spec"]["execution_config"]["log_level"] = "DEBUG"
                    replacement["deployment_spec_digest"] = canonical_deployment_spec_digest(
                        replacement["deployment_spec"]
                    )
                    stop_subject = cfg["startup_subject"]
                    other_stop = auth.verify(
                        subject=stop_subject,
                        signed_envelope_bytes=signed(
                            stop_subject,
                            changed_stop,
                            Ed25519PrivateKey.from_private_bytes(bytes([88]) * 32),
                            "plan43-live-opening-fixture",
                        ),
                    )
                    await state.record_desired_command(
                        command=other_stop.command,
                        command_fingerprint=other_stop.command_fingerprint,
                        verification_receipt=other_stop.verification_receipt,
                    )
                    with pytest.raises(
                        PlatformFenceError, match="platform_storage_binding_differs"
                    ):
                        await host.stop_at_signed_boundary(other_stop)
            else:

                def publish_open_fill():
                    with scenario.lock:
                        scenario.open()
                        scenario.wallet["openPositions"][0][5:7] = [str(100 * 10**18), 5]
                        scenario.wallet["balance"] = str(900 * 10**18)
                        scenario.wallet["locked"] = str(100 * 10**18)
                        scenario.wallet["funds"]["availableBalance"] = scenario.wallet["balance"]

                if late_open_fill:
                    original = state.load_order_reservation_sync(
                        authority.deployment_instance_id, str(opening_order.client_order_id)
                    )
                    assert original.reserved_notional == 500 and original.filled_quantity == 0
                    assert not runtime.cache.positions_open()
                    missing_order = "plan43-reserved-before-native-dispatch"
                    with boundary.dispatch_control():
                        missing_reservation = state.reserve_order_notional_sync(
                            event_id="fixture-reservation-before-dispatch",
                            deployment_instance_id=authority.deployment_instance_id,
                            client_order_id=missing_order,
                            policy_id=policy_id,
                            requested_notional=Decimal(50),
                        )
                else:
                    publish_open_fill()
                    await _until(lambda: runtime.cache.positions_open(), runtime.task)
                    assert [str(position.id) for position in runtime.cache.positions_open()] == [
                        "PT-9001"
                    ]
                    with boundary.dispatch_control():
                        held.require_fresh_risk_observation(policy_id, False, cache=runtime.cache)
                    with state._outbox._connect() as connection:
                        (risk_lot,) = connection.execute(
                            "SELECT * FROM runner_position_exposure_lot WHERE position_id='PT-9001'"
                        ).fetchall()
                        connection.execute(
                            "DELETE FROM runner_position_exposure_lot WHERE position_id='PT-9001'"
                        )
                    try:
                        unowned = buy()
                        assert (
                            strategy.submit_order(unowned, client_id=ClientId("PAPERTRADE"))
                            is False
                        )
                        assert (
                            runtime.cache.order(unowned.client_order_id) is None
                            and len(scenario.posts) == 1
                        )
                    finally:
                        with state._outbox._connect() as connection:
                            connection.execute(
                                "INSERT INTO runner_position_exposure_lot VALUES(?,?,?,?,?,?)",
                                tuple(risk_lot),
                            )
                    with pytest.raises(RuntimeAuthorityError, match="requires its signed STOP"):
                        await host.stop(instance)
                assert not runtime.task.done() and len(scenario.posts) == 1
                supervisor, stop, stop_wire = await receive_stop()
                if recover_stop:
                    original_native_strategy = str(strategy.strategy_id)
                    assert lease.papertrade_native_strategy_id == original_native_strategy
                    runtime.handle.stop()
                    await asyncio.wait_for(asyncio.shield(runtime.task), timeout=5)
                    assert host.node_holder() is None
                    assert handoff.observe(account).lock_state == "free"
                    assert len(scenario.posts) == 1
                    # Drop fixture references to the disposed Native kernel before
                    # testing the independent process and OS journal lock.
                    original_node_task = None
                    runtime = None
                    held = None
                    strategy = None
                    gc.collect()
                    if late_open_fill:
                        publish_open_fill()
                    revoked = _verified_policy(
                        policy_key,
                        revision=2,
                        previous=_prior(verified_policy),
                        status="revoked",
                        tenant_id=verified_policy.policy.tenant_id,
                        runner_id=verified_policy.policy.runner_id,
                        trading_mode="live",
                        settlement_currency="USDC",
                        effective_at=render_utc(policy_time),
                        expires_at=render_utc(policy_time + timedelta(hours=1)),
                    )
                    await state.record_verified_runner_safety_policy(revoked)
                    with pytest.raises(RunnerStateAuthorityError, match="not active"):
                        await state.load_effective_runner_safety_policy("live")
                    crashed = await _kill_reconciled_stop_owner(
                        tmp_path,
                        origin=origin,
                        registry=registry,
                        handoff=handoff,
                        account=account,
                        stop_wire=stop_wire,
                    )
                    assert state.papertrade_stop_recovery_snapshot(stop).current_owner_id == UUID(
                        crashed["owner_id"]
                    )
                    assert crashed["strategy_id"] == original_native_strategy
                    assert len(scenario.posts) == 1
                    if late_open_fill:
                        assert (
                            state.load_order_reservation_sync(
                                authority.deployment_instance_id, str(opening_order.client_order_id)
                            )
                            == original
                        )
                        emit = emitter.emit_sync
                        signing_attempts = 0

                        def interrupt_first_fill_signature(fact_authority, facts):
                            nonlocal signing_attempts
                            facts = tuple(facts)
                            if not is_original_fill(facts) or signing_attempts >= 2:
                                return emit(fact_authority, facts)
                            signing_attempts += 1
                            # Read from a second connection, outside the STOP writer.
                            with state._outbox._connect() as connection:
                                (reserved,) = connection.execute(
                                    "SELECT reserved_notional FROM order_reservation "
                                    "WHERE deployment_instance_id=? AND client_order_id=?",
                                    (instance, original_order_id),
                                ).fetchone()
                                assert Decimal(reserved) == 500
                            assert recovered_fill_packets() == []
                            batch_id = emit(fact_authority, facts)
                            assert batch_id is not None
                            if signing_attempts == 1:
                                raise RuntimeError("fixture interruption after signed fill writes")
                            return batch_id

                        monkeypatch.setattr(emitter, "emit_sync", interrupt_first_fill_signature)
                    stop_coordinator = command_coordinator(supervisor)
                    await _recover_durable_commands(
                        state_store=state, command_runtime=stop_coordinator, capability=capability
                    )
                    stopping = asyncio.create_task(stop_coordinator.recoveries_settled())
                else:
                    stopping = asyncio.create_task(
                        supervisor.apply_non_running(
                            delivery_id="plan43-signed-stop-fixture",
                            verified=stop,
                        )
                    )
                try:
                    stop_runtime = runtime
                    if recover_stop:
                        stop_runtime = await _until(
                            lambda: host._active_nodes.get(instance), stopping
                        )
                        recovered = host._papertrade_runtimes[instance]
                        assert recovered._risk_blocker.is_frozen()
                        assert recovered._lease.process_epoch > crashed["epoch"]
                        assert recovered._lease.owner_id != lease.owner_id
                        assert (
                            recovered._lease._papertrade_journal.journal_id
                            == lease._papertrade_journal.journal_id
                        )
                        assert (
                            recovered._lease._papertrade_journal.path
                            == lease._papertrade_journal.path
                        )
                        assert type(recovered._strategy).__name__ == "RecoveryStrategy"
                        assert str(recovered._strategy.strategy_id) == original_native_strategy
                        assert flow.count("strategy") == 1 and len(native_holds) == 2
                        with pytest.raises(
                            PlatformFenceError, match="platform_desired_not_running"
                        ):
                            recovered._lease.assert_current()
                    await _until(lambda: scenario.ids.get("closePositions"), stop_runtime.task)
                    if recover_stop:
                        # Native applies startup reconciliation before dispatching
                        # Python callbacks. Check the actual cached execution event.
                        restored_order = stop_runtime.cache.order(opening_order.client_order_id)
                        assert restored_order.status == OrderStatus.FILLED
                        assert any(
                            type(event).__name__ == "OrderUpdated"
                            and event.client_order_id == opening_order.client_order_id
                            and str(event.strategy_id) == original_native_strategy
                            for event in restored_order.events()
                        )
                    if late_open_fill:
                        booked = state.load_order_reservation_sync(
                            authority.deployment_instance_id, str(opening_order.client_order_id)
                        )
                        assert booked.policy_id == original.policy_id
                        assert booked.reserved_notional == 0 and booked.filled_exposure == 500
                        (fill,) = [
                            event
                            for event in restored_order.events()
                            if type(event).__name__ == "OrderFilled"
                        ]
                        with recovered._lease.papertrade_stop_action(stop):
                            host._runner_safety_boundaries[instance].on_order_event(fill)
                            bridge = stop_runtime.recovered_opening_fact_bridge
                            bridge.emit_recovered_opening_facts(
                                bridge.recovered_opening_facts(fill)
                            )
                        assert (
                            state.load_order_reservation_sync(
                                authority.deployment_instance_id, str(opening_order.client_order_id)
                            )
                            == booked
                        )
                        assert signing_attempts == 2
                        (signed_fill,) = recovered_fill_packets()
                        _, envelope = signed_fill
                        assert envelope["generation"] == authority.generation
                        assert envelope["deployment_instance_id"] == instance
                        assert [fact["kind"] for fact in envelope["facts"]] == [
                            "execution_fill",
                            "fill",
                            "fee",
                        ]
                        assert envelope["facts"][0]["venue_trade_id"] == str(fill.trade_id)
                        Ed25519PublicKey.from_public_bytes(identity.public_key_bytes).verify(
                            base64.urlsafe_b64decode(envelope["signature"] + "=="),
                            runner_fact_signing_preimage(envelope),
                        )
                    assert (
                        len(scenario.posts) == 2
                        and scenario.posts[-1]["action"] == "closePositions"
                    )
                    assert scenario.posts[-1]["signed"]["positionIds"] == ["9001"]
                    assert handoff.observe(account).lock_state == "held" and not stopping.done()
                    if legacy_booked_fill:
                        with recovered._lease.papertrade_stop_action(stop):
                            (queued,) = state.pending_recovered_opening_facts_sync(
                                authority.deployment_instance_id
                            )
                        assert is_original_fill(queued) and recovered_fill_packets() == []
                    with scenario.lock:
                        scenario.close()
                        scenario.history[0]["marginRaw"] = str(100 * 10**18)
                        scenario.history[0]["leverage"] = 5
                        scenario.receipt_ready = True
                    if late_open_fill:
                        await _until(
                            lambda: (
                                not stop_runtime.cache.positions_open()
                                and not recovered._read_account().positions
                                and state.load_order_reservation_sync(
                                    authority.deployment_instance_id,
                                    str(opening_order.client_order_id),
                                ).filled_exposure
                                == 0
                            ),
                            stop_runtime.task,
                        )
                        assert handoff.observe(account).lock_state == "held" and not stopping.done()
                        assert (
                            await state.load_engine_lifecycle_state(stop)
                        ).desired_status == "recorded"
                        assert (
                            state.load_order_reservation_sync(
                                authority.deployment_instance_id, missing_order
                            )
                            == missing_reservation
                        )
                        # Remove the deliberately stranded fixture reservation only
                        # after checking that STOP neither blocks the separate close
                        # nor releases the unknown reservation by itself.
                        with recovered._lease.papertrade_stop_action(stop):
                            state.release_order_reservation_sync(
                                event_id="fixture-cleanup-stranded-reservation",
                                deployment_instance_id=authority.deployment_instance_id,
                                client_order_id=missing_order,
                                reason="canceled",
                            )
                    if legacy_booked_fill:
                        await _until(
                            lambda: (
                                not stop_runtime.cache.positions_open()
                                and not recovered._read_account().positions
                            ),
                            stop_runtime.task,
                        )
                        assert handoff.observe(account).lock_state == "held" and not stopping.done()
                        assert (
                            await state.load_engine_lifecycle_state(stop)
                        ).desired_status == "recorded"
                        with recovered._lease.papertrade_stop_action(stop):
                            assert state.pending_recovered_opening_facts_sync(
                                authority.deployment_instance_id
                            ) == (queued,)
                        assert recovered_fill_packets() == []
                        signer_available = True
                    await asyncio.wait_for(stopping, timeout=18)
                    if recover_stop:
                        assert (
                            await state.load_engine_lifecycle_state(stop)
                        ).desired_status == "applied"
                        assert stop_runtime.task.done()
                        assert state.papertrade_stop_recovery_snapshot(stop) is None
                        reservation = state.load_order_reservation_sync(
                            authority.deployment_instance_id, str(opening_order.client_order_id)
                        )
                        assert reservation.filled_exposure == reservation.reserved_notional == 0
                        if late_open_fill:
                            print(
                                "Recovered opening booked once; other booked risk drained while an unknown reservation stayed held",
                                flush=True,
                            )
                        if legacy_booked_fill:
                            assert len(recovered_fill_packets()) == 1
                            with state._outbox._connect() as connection:
                                assert (
                                    connection.execute(
                                        "SELECT count(*) FROM runner_recovered_opening_facts"
                                    ).fetchone()[0]
                                    == 0
                                )
                            print(
                                "Booked opening was signed after confirmed flat recovery",
                                flush=True,
                            )
                        print(
                            "After SIGKILL, Host recovered the original journal under signed STOP and flattened",
                            flush=True,
                        )
                finally:
                    if not stopping.done():
                        stopping.cancel()
                        await asyncio.gather(stopping, return_exceptions=True)
                print(
                    "Signed MODE STOP drained the original 500 USD position and retired its account lock",
                    flush=True,
                )
        elif not stop_before_release:
            await host.stop(instance)
        assert host.node_holder() is None
        assert original_node_task is None or original_node_task.done()
        assert handoff.observe(account).lock_state == "free"
        assert len(scenario.posts) == (1 if cancel_pending else 2 if signed_stop else 0)
        assert (
            await state.record_opening_release(
                auth, subject=subject, signed_envelope=confirmation_wire
            )
            == "replayed"
        )
        with state._outbox._connect() as connection:
            owner = connection.execute(
                "SELECT owner_id,process_epoch FROM runner_opening_confirmations"
            ).fetchone()
            assert tuple(owner) == (str(lease.owner_id), lease.process_epoch)
        if late_open_fill or legacy_booked_fill:
            for packet in await state._outbox.pending(limit=256):
                ack = await js.publish(
                    packet.subject, packet.payload, headers={"Nats-Msg-Id": str(packet.batch_id)}
                )
                await state._outbox.commit_puback(
                    packet.batch_id,
                    broker_stream=ack.stream,
                    broker_sequence=ack.seq,
                    broker_domain=ack.domain or None,
                    duplicate=bool(ack.duplicate),
                )
            assert await state._outbox.pending() == []

    finally:
        if stop_coordinator is not None:
            await stop_coordinator.close_recoveries()
        if stop_subscription is not None:
            await stop_subscription.unsubscribe()
        await host.close()
        material.quarantine.destroy()
        registry.close()
        await nc.close()
