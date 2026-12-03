"""Keep the loopback venue alive while replacing its original execution process."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import ipaddress
import json
import os
import signal
import sqlite3
import sys
import time
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from urllib.request import urlopen
from uuid import UUID, uuid4

import nats
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from custos_toolkit.contracts.strategy_execution import canonical_json_bytes
from nats.js.errors import NotFoundError
from nautilus_trader.adapters import papertrade
from tests.unit.adapters.papertrade.test_execution_recovery import _until

from custos.cli._daemon import (
    _build_runner_safety_boundary_factory,
    _recover_durable_commands,
    _runner_fact_authority,
)
from custos.core import platform_process_fence
from custos.core.credential_resolver import VaultRunnerCredentialResolverV1
from custos.core.engine_lifecycle import EngineLifecycleSupervisor
from custos.core.engine_protocol import EngineLifecycleAuthority
from custos.core.local_runtime_state import RuntimeAuthorityRegistry
from custos.core.machine_credential_vault import MachineCredential
from custos.core.order_reservation_boundary import RunnerReservationBoundary
from custos.core.platform_process_fence import PlatformProcessRegistry
from custos.core.platform_process_identity import (
    PlatformAuthorityBinding,
    papertrade_opening_account,
)
from custos.core.runner_command_intake import (
    CommandDeliveryPolicy,
    CommandIntakeCoordinator,
    CrucibleRunnerCommandAuthenticator,
)
from custos.core.runner_command_runtime import RunnerCommandRuntimeCoordinator
from custos.core.runner_fact import (
    RunnerCapabilityReceipt,
    RunnerFactEmitter,
    RunnerFactIdentity,
    RunnerFactOutbox,
    RunnerStateStore,
)
from custos.core.runner_safety_policy import DurableRunnerSafetyPolicyResolver
from custos.engines.nautilus import papertrade_platform_opening as opening
from custos.engines.nautilus import production_handoff, production_preflight
from custos.engines.nautilus.host import NtTradingNodeHost
from custos.engines.nautilus.native_opening_inventory import NativeRuntimeArtifactIdentity
from custos.engines.nautilus.papertrade_platform_opening import PapertradeClosedOpening
from custos.engines.nautilus.platform_account_identity import PlatformExecutionProcessFence
from custos.engines.nautilus.production_handoff_chain import FinalizedSessionObservation
from custos.local.authorization import (
    LocalOperatorAuthority,
    LocalPermitAuthenticator,
    LocalRunPermitV1,
    local_operator_key_id,
    sign_local_permit,
)
from custos.local.manifest import parse_local_manifest
from custos.local.prepared_handoff import PlatformHandoffTrustV1
from tests.integration.plan43_returned_local_fixture import (
    ReturnedLocalCandidate,
    exercise_returned_local_run,
)
from tests.test_local_permit import utc
from tests.test_local_run_manifest import manifest_document
from tests.test_local_runtime_state import probe
from tests.test_platform_return_authorization import _owner_envelope
from tests.test_runtime_authority import account as fixture_account


async def _kill_opening_process(origin, scenario, directory):
    temp_root = directory / "opening-process"
    ready = directory / "opening-in-flight.json"
    output_path = directory / "opening-process.log"
    fixture = Path(__file__).with_name("plan43_native_mode_fixture.py")
    with output_path.open("wb") as output:
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "pytest",
            "-qs",
            "--basetemp",
            str(temp_root),
            f"{fixture}::test_same_mode_broker_and_native_hold",
            env={
                **os.environ,
                "PLAN43_NATIVE_OPEN_CRASH_ROLE": "opening",
                "PLAN43_NATIVE_OPEN_CRASH_ORIGIN": origin,
                "PLAN43_NATIVE_OPEN_CRASH_TOKEN": scenario.opening_control_token,
                "PLAN43_NATIVE_OPEN_CRASH_READY": str(ready),
            },
            stdout=output,
            stderr=asyncio.subprocess.STDOUT,
        )
    exited = asyncio.create_task(child.wait())
    try:
        async with asyncio.timeout(42):
            while not ready.is_file():
                assert not exited.done(), "original Custos exited before the in-flight checkpoint"
                await asyncio.sleep(0.05)
        checkpoint = json.loads(ready.read_text())
        root = Path(checkpoint["root"])
        assert root.resolve().is_relative_to(temp_root.resolve())
        account = fixture_account(wallet_address=checkpoint["wallet"])
        shared_handoff = os.environ.get("PLAN43_NATIVE_HANDOFF_DIRECTORY")
        control = (Path(shared_handoff) if shared_handoff else root) / "control"
        handoff = RuntimeAuthorityRegistry.open(control, identity_probe=probe)
        assert not exited.done() and handoff.observe(account).lock_state == "held"
        with scenario.lock:
            if checkpoint["intent_id"] is None:
                assert scenario.posts == [] and scenario.ids == {}
            else:
                assert [item["action"] for item in scenario.posts] == ["openPosition"]
                assert scenario.ids["openPosition"] == checkpoint["intent_id"]
            assert not scenario.wallet["openPositions"]
    except (AssertionError, TimeoutError) as error:
        raise AssertionError(output_path.read_text(errors="replace")[-8000:]) from error
    finally:
        if child.returncode is None:
            child.kill()
        await asyncio.wait_for(exited, timeout=5)
    assert child.returncode == -signal.SIGKILL
    assert handoff.observe(account).lock_state == "free"
    print("Killed the original Custos opening process with its opening unresolved", flush=True)
    return checkpoint, handoff


async def _complete_no_fill(scenario, recovered, runtime, stopped, state, checkpoint, monkeypatch):
    intent = checkpoint["intent_id"]
    order_id = checkpoint["order_id"]
    instance = UUID(checkpoint["instance_id"])
    account = papertrade_opening_account(recovered._lease._account.context)
    await _until(lambda: scenario.cancellations, runtime.task)
    assert scenario.cancellations == [intent]
    assert state.load_order_reservation_sync(instance, order_id).reserved_notional == 500
    assert recovered._handoff.observe(account).lock_state == "held" and not stopped.done()
    with scenario.lock:
        scenario.advance()
        scenario.wallet["operations"] = []
        scenario.wallet["intentOutcomes"] = [[intent, "cancelled"]]
        early_block = scenario.wallet["indexedThroughBlock"]
    await _until(lambda: recovered._read_account().source_block >= early_block, runtime.task)
    assert state.load_order_reservation_sync(instance, order_id).reserved_notional == 500
    assert not stopped.done()

    signed_deadline = int(scenario.posts[0]["signed"]["deadline"])
    covered_at = signed_deadline + 1
    with scenario.lock:
        scenario.advance()
        block = scenario.wallet["indexedThroughBlock"]
        scenario.wallet["indexedThroughTimestamp"] = covered_at
        scenario.cancel_coverage_block = block, covered_at
    probe = recovered._prepared[2]

    def terminal_proof():
        observed = json.loads(probe.order_evidence_json(order_id))
        return observed["proof"]["source"] if observed["kind"] == "proven_no_fill" else None

    proof = await _until(terminal_proof, runtime.task)
    assert proof["kind"] == "canceled_with_coverage"
    assert proof["coverage"]["deadline"] == signed_deadline
    assert proof["coverage"]["account_block"] == block
    assert proof["coverage"]["block_timestamp"] == covered_at
    assert any(
        start <= block <= end and intent in intents for start, end, intents in scenario.cancel_scans
    )
    with monkeypatch.context() as clock:
        # Keep Native's real deadline check. Advance the Host and registry clocks
        # after the loopback index has sealed the real journal proof.
        observed_time = SimpleNamespace(time=lambda: covered_at + 0.1, monotonic=time.monotonic)
        clock.setattr(opening, "time", observed_time)
        clock.setattr(platform_process_fence, "time", observed_time)
        await asyncio.wait_for(stopped, timeout=9)
    with state._outbox._connect() as connection:
        (event_id,) = connection.execute(
            "SELECT event_id FROM runner_order_reservation_event WHERE client_order_id=? AND event_kind='release'",
            (order_id,),
        ).fetchone()
    assert event_id.startswith(f"papertrade-stop-no-fill:{instance}:{checkpoint['journal_id']}:")
    assert [item["action"] for item in scenario.posts] == ["openPosition"]
    assert scenario.cancellations == [intent]
    print(
        "Cold STOP recovered terminal no-fill coverage and released the original reservation",
        flush=True,
    )


def _return_documents(account, committed, retired, candidate, *, external_owner=False):
    if candidate is None:
        manifest = manifest_document()
        materials = Path(os.environ["PLAN43_FIXED_STRATEGY_MATERIALS"])
        manifest["artifact"] = json.loads(
            (materials / "strategy-artifact-ref-v1.json").read_bytes()
        )
        manifest["entry_point"] = json.loads(
            (materials / "strategy-manifest-v1.json").read_bytes()
        )["entry_point"]
        manifest["release_bom_sha256"] = hashlib.sha256(
            (materials / "strategy-release-bom-v1.json").read_bytes()
        ).hexdigest()
        manifest["effective_config_digest"] = os.environ["PLAN43_FIXED_EFFECTIVE_CONFIG_SHA256"]
    else:
        manifest = json.loads((candidate.materials / "run.json").read_bytes())
        manifest["run_id"] = str(uuid4())
    manifest["account"] = asdict(account)
    manifest_raw = canonical_json_bytes(manifest)
    manifest = parse_local_manifest(manifest_raw)
    operator = Ed25519PrivateKey.generate()
    operator_id = "return-operator-fixture"
    key_id = local_operator_key_id(operator.public_key())
    authenticator = LocalPermitAuthenticator(
        {key_id: LocalOperatorAuthority(operator_id, operator.public_key())}
    )
    now = datetime.now(UTC)
    permit = LocalRunPermitV1(
        schema_version=1,
        permit_id=uuid4(),
        run_id=manifest.run_id,
        manifest_digest=manifest.digest,
        account_scope=account.scope_digest,
        control_registry_id=committed.request.control_registry_id,
        authorization_epoch=committed.target_authorization_epoch + 1,
        operator_id=operator_id,
        key_id=key_id,
        issued_at_utc=utc(now - timedelta(seconds=1)),
        not_before_utc=utc(now),
        expires_at_utc=utc(now + timedelta(minutes=90 if candidate else 10)),
        exit_until_utc=utc(now + timedelta(hours=3)),
    )
    permit_raw = sign_local_permit(permit, operator)
    owner = Ed25519PrivateKey.from_private_bytes(bytes([13]) * 32)
    trust = PlatformHandoffTrustV1(
        schema_version=1,
        tenant_id=committed.prepared.tenant_id,
        runner_id=committed.prepared.target_runner_id,
        key_id="test-prepared-receipt" if external_owner else "fixture-platform-owner",
        public_key_hex=owner.public_key().public_bytes_raw().hex(),
    )
    issued = int(now.timestamp())
    return_transfer_id = str(uuid4())
    target = {
        "run_id": str(manifest.run_id),
        "authorization_epoch": permit.authorization_epoch,
        "manifest_sha256": manifest.digest,
        "permit_sha256": hashlib.sha256(permit_raw).hexdigest(),
    }
    documents = {
        "return_transfer_id": return_transfer_id,
        "target": target,
        "trust": trust,
        "authenticator": authenticator,
        "target_manifest": manifest_raw,
        "target_permit": permit_raw,
        "operator_public_key": operator.public_key().public_bytes_raw().hex(),
    }
    if not external_owner:
        documents["authorization"] = _owner_envelope(
            {
                "schema_version": "alephain.crucible.runtime-handoff-return.v1",
                "return_transfer_id": return_transfer_id,
                "tenant_id": trust.tenant_id,
                "runner_id": str(trust.runner_id),
                "control_registry_id": str(permit.control_registry_id),
                "account_scope": account.scope_digest,
                "source": {
                    "deployment_instance_id": str(retired.deployment_instance_id),
                    "authorization_epoch": committed.target_authorization_epoch,
                    "handoff_commit_sha256": retired.handoff_commit_sha256,
                    "stop_witness_sha256": hashlib.sha256(retired.canonical_document()).hexdigest(),
                },
                "target": target,
                "issued_at_unix": issued,
                "expires_at_unix": issued + 90,
            },
            owner,
        )
    return documents


async def _read_owner_fixture_file(path: Path, *, timeout: int = 20) -> bytes:
    async with asyncio.timeout(timeout):
        while not path.exists():
            await asyncio.sleep(0.025)
    return path.read_bytes()


async def _verify_return_venue(
    origin, scenario, handoff, registry, state, context, stop, monkeypatch
):
    from custos.cli.subcommands import local
    from custos.local import production_identity
    from custos.local.prepared_handoff import PRODUCTION_HANDOFF_TRUST

    shared_handoff = os.environ.get("PLAN43_NATIVE_HANDOFF_DIRECTORY")
    directory = Path(shared_handoff) if shared_handoff else None
    if directory is not None:
        await _read_owner_fixture_file(directory / "return-stop-projected")
    account = papertrade_opening_account(context)
    with handoff.account_guard(account, require_registered=True) as guard:
        retired = guard.verify_platform_return_source(registry, state, context, stop)
        committed = guard.verify_platform_handoff_opening(context)
    reader = registry.open_papertrade_return_reader(
        context.authority.deployment_instance_id,
        tenant_id=context.tenant_id,
        runner_id=context.runner_id,
    )
    loaded_context, loaded_stop = reader.load_papertrade_return_commands(
        context.authority.deployment_instance_id
    )
    assert loaded_context == context and loaded_stop.command_fingerprint == stop.command_fingerprint
    with reader._outbox._connect() as connection:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("DELETE FROM desired_deployments")
    with scenario.lock:
        scenario.advance()
        scenario.wallet["indexedThroughTimestamp"] = int(time.time())
        scenario.wallet["sessionKeys"] = []
        block = scenario.wallet["indexedThroughBlock"]
        timestamp = scenario.wallet["indexedThroughTimestamp"]

    def public_wallet(address):
        assert address == account.wallet_address
        with urlopen(origin + "state/user/live?wallet=" + address, timeout=3) as stream:
            assert stream.readline().startswith(b"event: wallet")
            return json.loads(stream.readline().removeprefix(b"data: "))

    def chain(selected, *, addresses, minimum_block, minimum_timestamp, maximum_age):
        assert selected == account and addresses == {retired.flat.checkpoint.session_address}
        assert minimum_block <= block and minimum_timestamp <= timestamp
        assert maximum_age == 15
        return FinalizedSessionObservation(block, "0x" + "1" * 64, timestamp, True)

    candidate = ReturnedLocalCandidate.configured()
    documents = _return_documents(
        account, committed, retired, candidate, external_owner=directory is not None
    )
    manifest, permit, authorization = (
        handoff.root.parent / name
        for name in ("return-run.json", "return-permit.json", "return-authorization.json")
    )
    manifest.write_bytes(documents["target_manifest"])
    permit.write_bytes(documents["target_permit"])
    protected_trust = documents["trust"].canonical_bytes()
    args = argparse.Namespace(
        run_manifest=manifest, permit=permit, return_authorization=authorization
    )
    native = SimpleNamespace(path=manifest, sha256="f" * 64, version="fixed-candidate")
    profile = SimpleNamespace(
        runner=object(),
        nautilus=native,
        management_private_key=object(),
        authenticator=lambda: documents["authenticator"],
    )

    async def measured(protected_path, *, archive_sha256, distribution_version):
        assert (protected_path, archive_sha256, distribution_version) == (
            native.path,
            native.sha256,
            native.version,
        )

    def load_registry(selected, *, read_only=False):
        assert selected is profile
        return RuntimeAuthorityRegistry.open(
            handoff.root, identity_probe=probe, read_only=read_only
        )

    measured_runner = []

    def runner_wheel(selected, distribution, package):
        assert (selected, distribution, package) == (profile.runner, "custos-runner", "custos")
        measured_runner.append(True)

    with monkeypatch.context() as fixture:
        fixture.setattr(production_preflight, "_public_wallet", public_wallet)
        fixture.setattr(production_handoff, "observe_old_sessions_on_chain", chain)
        fixture.setattr(
            PlatformProcessRegistry,
            "open_machine_authority",
            lambda *, read_only: PlatformProcessRegistry.open_registered(
                registry.binding, read_only=read_only
            ),
        )
        fixture.setattr(production_handoff, "open_production_registry", load_registry)
        fixture.setattr(production_handoff, "measure_installed_python_wheel", runner_wheel)
        fixture.setattr(production_handoff, "measure_native_runtime_archive", measured)
        fixture.setattr(production_handoff, "system_path", lambda path: path)
        fixture.setattr(production_identity, "load_production_service_identity", lambda: profile)
        fixture.setattr(production_identity, "require_inaccessible_signer", lambda _: None)
        fixture.setattr(
            production_identity,
            "read_system_file",
            lambda path: protected_trust if path == PRODUCTION_HANDOFF_TRUST else path.read_bytes(),
        )
        if directory is not None:
            credential = json.loads(os.environ["PLAN43_MODE_NATIVE_FIXTURE"])["handoff_credential"]
            machine = MachineCredential(
                tenant_id=committed.prepared.tenant_id,
                runner_id=committed.prepared.target_runner_id,
                credential_id=UUID(credential["credential_id"]),
                credential_version=credential["credential_version"],
                credential_valid_until=datetime.now(UTC) + timedelta(minutes=2),
                machine_key_id=credential["machine_key_id"],
                machine_credential="rkc1.plan43-isolated-fixture",
                private_key_bytes=bytes([26]) * 32,
            )
            fixture.setattr(
                production_handoff, "read_production_handoff_principal", lambda _: machine
            )
            with handoff.account_guard(account, require_registered=True) as guard:
                source = await production_handoff.export_signed_platform_return_source(
                    profile, guard, registry, state, context, stop
                )
            request = directory / "return-authorization.request.json"
            temporary = request.with_suffix(".pending")
            temporary.write_bytes(
                canonical_json_bytes(
                    {
                        "return_transfer_id": documents["return_transfer_id"],
                        "source_proof_json": source.decode("ascii"),
                        "target": documents["target"],
                    }
                )
            )
            temporary.rename(request)
            documents["authorization"] = await _read_owner_fixture_file(
                directory / "return-authorization.response.json", timeout=30
            )
            with scenario.lock:
                scenario.advance()
                scenario.wallet["indexedThroughTimestamp"] = int(time.time())
                block = scenario.wallet["indexedThroughBlock"]
                timestamp = scenario.wallet["indexedThroughTimestamp"]
        authorization.write_bytes(documents["authorization"])
        assert await local._production_handoff_return_commit(args) == 0
        fixture.setattr(
            PlatformProcessRegistry,
            "open_machine_authority",
            lambda **_: pytest.fail("an exact retry must not reopen retired platform state"),
        )
        assert await local._production_handoff_return_commit(args) == 0
    assert measured_runner == ([True, True, True] if directory is not None else [True, True])
    doc = production_handoff.read_signed_platform_return_document(
        documents["authorization"], documents["trust"]
    )
    receipt = handoff.read_platform_return(account, doc.return_transfer_id)
    assert receipt.authorization_sha256 == hashlib.sha256(documents["authorization"]).hexdigest()
    approved = receipt.authorization
    assert approved.target.authorization_epoch == committed.target_authorization_epoch + 1
    assert receipt.source == retired and receipt.flat.finalized_block == block
    assert receipt.flat.native_block >= block and receipt.flat.public_block >= block
    with handoff.account_guard(account, require_registered=True) as guard:
        with pytest.raises(ValueError, match="source must be retired"):
            guard.verify_platform_handoff_opening(context)
    print(
        "Returned local ownership was committed after both authorizations and the flat venue check",
        flush=True,
    )
    if candidate is not None:
        await exercise_returned_local_run(
            candidate,
            origin=origin,
            scenario=scenario,
            handoff=handoff,
            receipt=receipt,
            manifest=manifest,
            permit=permit,
            operator_public_key=documents["operator_public_key"],
        )


async def recover_opening_after_sigkill(execution_source, directory, monkeypatch, native_sha):
    origin, scenario = execution_source
    checkpoint, handoff = await _kill_opening_process(origin, scenario, directory)
    root = Path(checkpoint["root"])
    instance = UUID(checkpoint["instance_id"])
    registry = PlatformProcessRegistry.open_registered(
        PlatformAuthorityBinding(
            root / "platform", UUID(checkpoint["registry_id"]), UUID(checkpoint["host_scope_id"])
        )
    )
    capability = RunnerCapabilityReceipt.load(root / "verified-receipt.json")
    identity = RunnerFactIdentity.from_private_bytes(bytes([93]) * 32, capability.key_id)
    outbox = RunnerFactOutbox(root / "runner.sqlite3")
    state = RunnerStateStore(
        outbox=outbox,
        identity=identity,
        tenant_id=capability.tenant_id,
        runner_id=capability.runner_id,
        authority_resolver=partial(_runner_fact_authority, capability),
    )
    original = await state.load_durable_desired_command(instance)
    assert original.command.lifecycle_state == "running"
    authority = EngineLifecycleAuthority.from_verified_command(original)
    context = state.platform_process_snapshot(authority).context
    account = papertrade_opening_account(context)
    assert account.wallet_address == checkpoint["wallet"]
    order_id = checkpoint["order_id"]
    outcome = os.environ.get("PLAN43_NATIVE_OPEN_CRASH_OUTCOME", "fill")
    assert outcome in {"fill", "cancel", "queued", "attempted"}
    cancel = outcome == "cancel"
    queued = outcome == "queued"
    attempted = outcome == "attempted"
    before_native = queued or attempted
    platform_ten = os.environ.get("PLAN43_NATIVE_PLATFORM_TEN") == "1"
    assert before_native == (checkpoint["intent_id"] is None)
    reserved = state.load_order_reservation_sync(instance, order_id)
    assert reserved.reserved_notional == 500 and reserved.filled_quantity == 0
    with registry._transaction(write=False) as connection:
        (phase,) = connection.execute(
            "SELECT phase FROM platform_process_claims WHERE owner_id=?", (checkpoint["owner_id"],)
        ).fetchone()
        assert phase == "claimed_closed"
    if cancel:
        record_event = RunnerReservationBoundary.on_order_event

        def miss_cancel_callback(boundary, event):
            if type(event).__name__ == "OrderCanceled" and str(event.client_order_id) == order_id:
                return
            record_event(boundary, event)

        # Exercise journal-backed settlement even if the callback is missed.
        monkeypatch.setattr(RunnerReservationBoundary, "on_order_event", miss_cancel_callback)

    execution_config = papertrade.PapertradeExecutionClientConfig
    data_config = papertrade.PapertradeDataClientConfig
    monkeypatch.setattr(
        papertrade,
        "PapertradeExecutionClientConfig",
        lambda *args, **kwargs: execution_config(
            *args, origin=origin, rpc_url=origin + "rpc", **kwargs
        ),
    )
    monkeypatch.setattr(
        papertrade,
        "PapertradeDataClientConfig",
        lambda: data_config(
            origin=origin, rpc_url=origin + "rpc", reference_info_url=origin + "reference"
        ),
    )
    fence = PlatformExecutionProcessFence(registry, state)

    async def open_preparation(actual_authority):
        assert actual_authority == authority
        return PapertradeClosedOpening(registry, state, handoff, authority)

    monkeypatch.setattr(fence, "open_papertrade_preparation", open_preparation)

    class FixtureVault:
        def decrypt(self, scope_id):
            assert scope_id == str(original.command.to_runtime_spec().credential_scope.scope_id)
            return {
                "api_key": account.wallet_address,
                "api_secret": "0x" + "6" * 64,
                "scope_digest": context.spec["credential_scope"]["scope_digest"],
                "permission_scope": "trade_no_withdraw",
            }

    credentials = VaultRunnerCredentialResolverV1(FixtureVault())
    host = NtTradingNodeHost(
        tenant_id=capability.tenant_id,
        runner_id=str(capability.runner_id),
        runner_fact_emitter=RunnerFactEmitter(outbox, identity, lambda: None),
        capability_receipt=capability,
        runner_safety_boundary_factory=_build_runner_safety_boundary_factory(
            state_store=state, safety_policy_resolver=DurableRunnerSafetyPolicyResolver(state)
        ),
        platform_process_fence=fence,
        native_runtime_artifact_identity=NativeRuntimeArtifactIdentity(native_sha, "0.64.0"),
        state_store=state,
        papertrade_stop_credential_resolver=credentials,
    )
    cfg = json.loads(os.environ["PLAN43_MODE_NATIVE_FIXTURE"])
    endpoint = urlsplit(cfg["url"])
    broker_host = "127.0.0.1" if endpoint.hostname == "localhost" else endpoint.hostname
    assert endpoint.scheme == "nats" and ipaddress.ip_address(broker_host).is_loopback
    nc = await nats.connect(
        f"nats://{broker_host}:{endpoint.port}", connect_timeout=2, max_reconnect_attempts=0
    )
    js = nc.jetstream()
    auth = CrucibleRunnerCommandAuthenticator(
        capability.tenant_id,
        capability.runner_id,
        frozenset({"live"}),
        {
            "plan43-live-opening-fixture": Ed25519PublicKey.from_public_bytes(
                bytes.fromhex(cfg["control_key"])
            )
        },
    )
    policy = CommandDeliveryPolicy()
    lifecycle = EngineLifecycleSupervisor(
        engine=host, state_store=state, artifact_capability=SimpleNamespace(ready=True)
    )
    coordinator = RunnerCommandRuntimeCoordinator(
        intake=CommandIntakeCoordinator(authenticator=auth, durability=state, policy=policy),
        durability=state,
        release_resolver=None,
        artifact_runtime=None,
        entry_point_loader=None,
        credential_resolver=credentials,
        engine_lifecycle=lifecycle,
        delivery_policy=policy,
        node_capacity=host,
        capability_binding=lambda _: None,
    )
    stopped = None
    try:
        await nc.publish(f"plan43.fixture.stop-ready.{instance}", b"ready")
        await nc.flush()
        async with asyncio.timeout(18):
            while True:
                try:
                    message = await js.get_last_msg(
                        "PLAN43_LIVE_OPENING_FIXTURE", cfg["startup_subject"]
                    )
                except NotFoundError:
                    await asyncio.sleep(0.05)
                    continue
                stop = auth.verify(subject=message.subject, signed_envelope_bytes=message.data)
                if stop.command.lifecycle_state == "stopped":
                    break
                await asyncio.sleep(0.05)
        assert stop.command.generation == authority.generation + 1
        await state.record_desired_command(
            command=stop.command,
            command_fingerprint=stop.command_fingerprint,
            verification_receipt=stop.verification_receipt,
        )
        with scenario.lock:
            if cancel:
                scenario.advance()
                scenario.wallet["operations"] = [
                    [checkpoint["intent_id"], "openPosition", *([None] * 8)]
                ]
            elif not before_native:
                scenario.open()
                scenario.wallet["openPositions"][0][5:7] = [str(100 * 10**18), 5]
                scenario.wallet["balance"] = str(900 * 10**18)
                scenario.wallet["locked"] = str(100 * 10**18)
                scenario.wallet["funds"]["availableBalance"] = scenario.wallet["balance"]

        await _recover_durable_commands(
            state_store=state, command_runtime=coordinator, capability=capability
        )
        stopped = asyncio.create_task(coordinator.recoveries_settled())
        runtime = await _until(lambda: host._active_nodes.get(str(instance)), stopped)
        recovered = host._papertrade_runtimes[str(instance)]
        recovered_owner_id = recovered._lease.owner_id
        assert recovered._lease.process_epoch > checkpoint["owner_epoch"]
        assert str(recovered._lease.owner_id) != checkpoint["owner_id"]
        assert str(recovered._lease._papertrade_journal.journal_id) == checkpoint["journal_id"]
        assert recovered._lease.papertrade_native_strategy_id == checkpoint["strategy_id"]
        assert recovered._risk_blocker.is_frozen()
        if attempted and not platform_ten:
            with scenario.lock:
                scenario.advance()
                fresh_block = scenario.wallet["indexedThroughBlock"]

            def reconciled():
                try:
                    source = recovered._read_account()
                except (RuntimeError, ValueError):
                    return False
                return (
                    source.account_source_healthy
                    and source.reconciliation_complete
                    and source.source_block >= fresh_block
                )

            await _until(reconciled, runtime.task)
            # Let the real drain process another reconciled observation.
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(stopped), timeout=1)
            assert (await state.load_engine_lifecycle_state(stop)).desired_status == "recorded"
            assert state.load_order_reservation_sync(instance, order_id) == reserved
            assert handoff.observe(account).lock_state == "held"
            assert scenario.posts == [] and scenario.cancellations == []
            await coordinator.close_recoveries()
            pending_stop = host._stops_in_flight.get(str(instance))
            runtime.handle.stop()
            await asyncio.wait_for(runtime.task, timeout=5)
            if pending_stop is not None:
                await asyncio.gather(pending_stop, return_exceptions=True)
            if str(instance) in host._active_nodes:
                host._release_stopped_node(str(instance), runtime)
            assert registry.read_papertrade_stop_witness(recovered_owner_id) is None
            print(
                "Cold STOP retained the reservation after a committed attempt without Native proof",
                flush=True,
            )
            return
        if cancel:
            await _complete_no_fill(
                scenario, recovered, runtime, stopped, state, checkpoint, monkeypatch
            )
        elif before_native:
            await asyncio.wait_for(stopped, timeout=15)
            assert scenario.posts == [] and scenario.cancellations == []
            with outbox._connect() as connection:
                (event_id,) = connection.execute(
                    "SELECT event_id FROM runner_order_reservation_event "
                    "WHERE client_order_id=? AND event_kind='release'",
                    (order_id,),
                ).fetchone()
            assert event_id == f"papertrade-stop-not-dispatched:{instance}:{order_id}"
            print("Cold STOP released the opening committed before Native dispatch", flush=True)
        else:
            await _until(lambda: scenario.ids.get("closePositions"), runtime.task)
            if platform_ten:
                with outbox._connect() as connection:
                    (record,) = connection.execute(
                        "SELECT receipt_json FROM runner_papertrade_native_send "
                        "WHERE instance_id=? AND client_order_id<>?",
                        (str(instance), order_id),
                    ).fetchall()
                assert (
                    json.loads(record["receipt_json"])["intent_id"]
                    == scenario.ids["closePositions"]
                )
            booked = state.load_order_reservation_sync(instance, order_id)
            assert booked.policy_id == reserved.policy_id and booked.filled_exposure == 500
            assert booked.reserved_notional == 0
            with scenario.lock:
                assert [item["action"] for item in scenario.posts] == [
                    "openPosition",
                    "closePositions",
                ]
                assert scenario.posts[-1]["signed"]["positionIds"] == ["9001"]
                assert handoff.observe(account).lock_state == "held" and not stopped.done()
                scenario.close()
                scenario.history[0]["marginRaw"] = str(100 * 10**18)
                scenario.history[0]["leverage"] = 5
                scenario.receipt_ready = True
            await asyncio.wait_for(stopped, timeout=18)
        assert (await state.load_engine_lifecycle_state(stop)).desired_status == "applied"
        assert handoff.observe(account).lock_state == "free" and host.node_holder() is None
        retired = registry.read_papertrade_stop_witness(recovered_owner_id)
        original_commit = handoff.read_handoff_commit(account)
        assert retired.deployment_instance_id == instance
        assert retired.process_epoch > checkpoint["owner_epoch"]
        assert retired.account_scope == account.scope_digest
        assert (
            retired.handoff_commit_sha256
            == hashlib.sha256(original_commit.canonical_payload().encode()).hexdigest()
        )
        assert retired.stop_fingerprint == stop.command_fingerprint
        assert retired.stop_generation == stop.command.generation
        assert str(retired.flat.checkpoint.journal_id) == checkpoint["journal_id"]
        assert retired.flat.trading_covered_block >= retired.flat.checkpoint.source_block
        with handoff.account_guard(account, require_registered=True) as guard:
            assert guard.verify_platform_return_source(registry, state, context, stop) == retired
        final = state.load_order_reservation_sync(instance, order_id)
        assert final.reserved_notional == final.filled_exposure == 0
        assert final.policy_id == reserved.policy_id
        if not cancel and not before_native:
            with scenario.lock:
                assert [item["action"] for item in scenario.posts] == [
                    "openPosition",
                    "closePositions",
                ]
        packets = await outbox.pending(limit=256)
        fills = [
            fact
            for packet in packets
            for fact in json.loads(packet.payload)["facts"]
            if fact.get("client_order_id") == order_id and fact["kind"] == "execution_fill"
        ]
        if cancel or before_native:
            assert fills == []
        else:
            assert len(fills) == 1 and fills[0]["venue_order_id"] == checkpoint["intent_id"]
        for packet in packets:
            ack = await js.publish(
                packet.subject, packet.payload, headers={"Nats-Msg-Id": str(packet.batch_id)}
            )
            await outbox.commit_puback(
                packet.batch_id,
                broker_stream=ack.stream,
                broker_sequence=ack.seq,
                broker_domain=ack.domain or None,
                duplicate=bool(ack.duplicate),
            )
        assert await outbox.pending() == []
        if platform_ten and outcome in {"fill", "attempted"}:
            await _verify_return_venue(
                origin, scenario, handoff, registry, state, context, stop, monkeypatch
            )
        print("Original opening SIGKILL recovered without sending a second opening", flush=True)
    finally:
        await coordinator.close_recoveries()
        if stopped is not None:
            await asyncio.gather(stopped, return_exceptions=True)
        await host.close()
        registry.close()
        await nc.close()
