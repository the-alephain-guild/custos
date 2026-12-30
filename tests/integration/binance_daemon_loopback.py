"""Two real daemon sessions on a private control plane and a loopback exchange.

All credentials and runtime signatures are temporary test inputs. Only the test
image metadata, registry, attestation verifier and venue are supplied locally.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import signal
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from custos.cli import _daemon as daemon
from custos.core import runtime_admission, toolkit_identity
from custos.core.machine_credential_vault import MachineCredentialVault
from custos.core.nats_transport import RunnerNatsTransportBundle, RunnerNatsTransportVault
from custos.core.readiness import is_ready_state, read_health_file
from custos.core.runner_fact import RunnerCapabilityReceipt
from custos.core.runner_toml import RunnerToml
from custos.core.runtime_identity import (
    RUNTIME_IMAGE_DIGEST_ENV,
    capability_contract_digest,
    installed_engine_version,
    observe_runtime_identity,
    require_declared_runtime,
)
from tests import live_admission_fixture as mounted
from tests.integration.binance_node_restart import CRASH, verify_recovery
from tests.integration.binance_opening_loopback import ACCOUNT_UID, gate
from tests.integration.runner_daemon_lifecycle_process import (
    _build_acceptance_strategy_release_runtime,
    _runtime_args,
    _timestamp_text,
)
from tests.integration.strategy_activation_loopback import local_build
from tests.signed_file_fixture import Authority
from tests.test_nt_trading_node_host import _credential


def _image(home, manifest, patch, recover):
    """Issue local acceptance documents once and reopen them after process death."""
    identity = manifest["runtime"]
    assert identity["engine_version"] == installed_engine_version()
    assert identity["image_digest"] == "sha256:" + "7" * 64
    assert identity["source_revision"] == "8" * 40
    patch.setenv(RUNTIME_IMAGE_DIGEST_ENV, identity["image_digest"])
    revision = home / "source-revision"
    patch.setattr(runtime_admission, "RUNTIME_SOURCE_REVISION_FILE", revision)
    patch.setattr(runtime_admission, "_platform", lambda: "linux/amd64")
    record = home / "mount.json"
    if not recover:
        revision.write_text(identity["source_revision"] + "\n")
        # Only the test document generator uses these parameters.
        patch.setattr(mounted, "IMAGE", identity["image_digest"])
        patch.setattr(mounted, "REVISION", identity["source_revision"])
        patch.setattr(mounted, "CONTRACT", capability_contract_digest(manifest))
        patch.setitem(mounted.cases.CANDIDATE, "digest", identity["image_digest"])
        patch.setitem(mounted.cases.CANDIDATE, "source_revision", identity["source_revision"])
        signed = mounted.Host(home, Authority())
        record.write_text(json.dumps(signed.environment()))
    inputs = runtime_admission.AdmissionInputs.from_environment(json.loads(record.read_text()))
    approval = runtime_admission.admit(inputs, home / "state")
    assert approval.decision.accepted, approval.decision.reason_code
    require_declared_runtime(
        manifest, observe_runtime_identity(os.environ), admission=approval.decision
    )
    return approval


def _args(data, home, machine, profile):
    key = home / "control.pub"
    args = _runtime_args(
        SimpleNamespace(
            database=home / "state.sqlite3",
            ready_file=home / "daemon.ready",
            nats_url="",
            ca_path=profile.ca_path,
            server_name="",
            pinned_issuer_public_key="",
        ),
        command_public_key_path=key,
    )
    args.enabled_modes = ("live",)
    args.engine = "nautilus"
    args.nats_live_url = profile.nats_url
    args.nats_live_server_name = "localhost"
    args.nats_live_issuer_public_key = profile.pinned_issuer_public_key
    args.tenant_id = machine.tenant_id
    args.runner_id = str(machine.runner_id)
    args.crucible_domain_key_id = "local-deployment"
    args.production_state_root = home / "state"
    args.runner_fact_snapshot_interval_secs = 1.0
    return args


def _install_vaults(data, home, args, machine, profile):
    """Install only test credentials. The next process gets paths, never new keys."""
    age_file = home / "test-identity"
    subprocess.run(["age-keygen", "-o", str(age_file)], capture_output=True, check=True)
    recipient = subprocess.check_output(["age-keygen", "-y", str(age_file)], text=True).strip()
    metadata = RunnerToml(
        tenant_id=machine.tenant_id,
        runner_id=str(machine.runner_id),
        backend_url=f"http://127.0.0.1:{data['port']}",
        credential_id=str(machine.credential_id),
        credential_version=machine.credential_version,
        credential_valid_until=_timestamp_text(machine.credential_valid_until),
        machine_key_id=machine.machine_key_id,
        machine_vault_path=str(args.machine_vault),
        enrolled_at=_timestamp_text(datetime.now(UTC).replace(microsecond=0)),
    )
    RunnerToml.write(args.runner_toml_path, metadata)
    MachineCredentialVault(args.machine_vault).persist(machine, age_recipient=recipient)
    RunnerNatsTransportVault(args.nats_transport_vault_dir, "live").persist(
        RunnerNatsTransportBundle(active=profile.credential, pending_operation=None),
        age_recipient=recipient,
    )
    args.crucible_domain_public_key.write_bytes(base64.b64encode(bytes.fromhex(data["control"])))
    scope, digest = data["daemon_scope"]
    assert str(UUID(scope)) == scope and len(digest) == 64
    payload = {scope: dict(_credential(), scope_digest=digest)}
    encrypted = subprocess.run(
        [
            "sops",
            "--encrypt",
            "--age",
            recipient,
            "--input-type",
            "json",
            "--output-type",
            "json",
            "/dev/stdin",
        ],
        input=json.dumps(payload).encode(),
        capture_output=True,
        check=True,
        timeout=20,
    ).stdout
    assert b"test-secret" not in encrypted
    args.vault_dir.mkdir(mode=0o700)
    (args.vault_dir / f"{scope}.enc").write_bytes(encrypted)


def _bind_fixtures(home, registry, market, patch, observed, recover):
    from custos.core.platform_process_fence import PlatformProcessRegistry
    from custos.engines.nautilus import binance_key_restrictions
    from custos.engines.nautilus.binance_account_uid import BinanceAccountUids
    from custos.engines.nautilus.binance_ledger import BinanceVenueLedgerSource
    from tests.engines.nautilus.test_binance_key_restrictions import _accepted, _json_opener
    from tests.test_binance_account_uid import Opener

    root = Path(os.environ["CUSTOS_LOCAL_CANDIDATE"]).resolve(strict=True)
    workflow, _ = local_build(root)
    for name in (
        "strategy-release-statement-v1.json",
        "strategy_supertrend-2.1.1-py3-none-any.whl",
    ):
        content = (root / "layers" / name).read_bytes()
        dest = home / "blobs" / "sha256" / hashlib.sha256(content).hexdigest()
        if not dest.exists():
            dest.write_bytes(content)

    def release(*, args, state_store, material_authority):
        return _build_acceptance_strategy_release_runtime(
            state_store=state_store,
            material_authority=material_authority,
            material_root=home / "blobs",
            cache_root=args.artifact_cache_dir,
            quarantine_root=args.artifact_quarantine_dir,
            activation_root=args.artifact_activation_dir,
            workflow_identity=workflow,
        )

    # The process registry and toolkit identity normally live at fixed image paths.
    patch.setattr(
        PlatformProcessRegistry,
        "open_machine_authority",
        staticmethod(lambda: PlatformProcessRegistry.open_registered(registry.binding)),
    )
    read = toolkit_identity._read_identity_file

    def mounted_identity(path):
        assert path == toolkit_identity.TOOLKIT_IDENTITY_FILE
        return read(root / "toolkit-identity.json")

    patch.setattr(toolkit_identity, "_read_identity_file", mounted_identity)
    real_build = daemon._build_host

    def build(*args, **options):
        store = options["state_store"]
        if recover:
            registry.require_registered_store(store)
        else:
            registry.register_store(store)
        host = real_build(*args, **options)
        observed.update(store=store, host=host)
        return host

    patch.setattr(daemon, "_build_host", build)
    patch.setattr(daemon, "_build_strategy_release_runtime", release)
    market.bind(patch, mode="live")
    patch.setattr(
        BinanceVenueLedgerSource,
        "_request_json",
        lambda _self, url, *, headers: market.read_ledger(url),
    )
    patch.setattr(
        daemon,
        "_venue_account_uids",
        lambda _engine, _proxy: BinanceAccountUids(opener=Opener({"uid": ACCOUNT_UID})),
    )
    patch.setattr(
        binance_key_restrictions, "venue_opener", lambda _proxy: _json_opener(_accepted())
    )


async def _watch(args, data, market, observed, recover):
    from tests.fixtures.binance_trading_loopback import exercise_protected_entry

    identity = UUID(data["instance"])
    instance = str(identity)
    while not args.ready_file.is_file() or "host" not in observed:
        await asyncio.sleep(0.05)
    store, host = observed["store"], observed["host"]
    health = read_health_file(args.ready_file)
    assert health and is_ready_state(health)
    assert health["transport_modes"] == {"live": True} and health["deployment_subscription"]
    assert health["runner_id"] == args.runner_id and health["live_admission"] == "accepted"
    print("Daemon ready with active control subscription", recover, flush=True)
    while True:
        if host.attached(instance) and instance in host._platform_process_leases:
            verified = await store.load_durable_desired_command(identity)
            state = await store.load_engine_lifecycle_state(verified)
            assert verified.command_fingerprint == data["fingerprint"]
            if state.desired_status == "applied" and gate(host, store, verified) == "released":
                if not recover or (
                    store.load_reduce_only_sync(identity)
                    and not host.takeover_in_progress(instance)
                ):
                    break
        await asyncio.sleep(0.05)
    if not recover:
        print("Automatic opening release applied by daemon", flush=True)
        await exercise_protected_entry(market, host, store, verified)
        print("First daemon exiting with original position and stop", flush=True)
        os._exit(CRASH)
    print("Daemon automatically recovered the signed deployment", flush=True)
    await verify_recovery(host, store, verified, market)
    # Keep the simulated price stream alive throughout human review. A silent
    # exchange must still lead to an unconfirmed valuation after the freshness limit.
    marks = 0
    while True:
        latest = await store.load_durable_desired_command(identity)
        if data.get("browser_stop") and latest.command.lifecycle_state == "running":
            await market.mark()
            marks += 1
            await asyncio.sleep(1)
            continue
        if latest.command.lifecycle_state == "stopped":
            state = await store.load_engine_lifecycle_state(latest)
            if state.desired_status == "applied" and await store._outbox.pending_counts() == (0, 0):
                assert not host.attached(instance)
                assert latest.command.generation == 2
                break
        await asyncio.sleep(0.1)
    if data.get("browser_stop"):
        assert marks > 0
        print("Loopback mark updates during operator review", marks, flush=True)
    print("Daemon applied signed stop and drained the outbox", flush=True)
    os.kill(os.getpid(), signal.SIGTERM)


async def exercise_daemon(data, home, machine, profile, registry, market, recover) -> None:
    """Run the daemon without calling its deploy, recovery, publication or stop methods."""
    assert profile.nats_url.startswith(("tls://127.0.0.1:", "tls://localhost:"))
    args = _args(data, home, machine, profile)
    observed = {}
    with pytest.MonkeyPatch.context() as patch:
        # The shared HTTP-only fixture sets NO_PROXY=*. A real live session
        # rejects every process-wide proxy setting, including that one.
        patch.delenv("NO_PROXY", raising=False)
        patch.setenv("HOME", str(home))
        patch.setenv("SOPS_AGE_KEY_FILE", str(home / "test-identity"))
        if not recover:
            _install_vaults(data, home, args, machine, profile)
        approval = _image(
            home,
            RunnerCapabilityReceipt.load(args.runner_capability).capability_manifest,
            patch,
            recover,
        )
        args.runtime_admission = approval
        _bind_fixtures(home, registry, market, patch, observed, recover)
        print(
            "Starting run_daemon with encrypted test vaults and signed test admission",
            recover,
            flush=True,
        )
        # The optional browser peer compiles its local pages on the first visit.
        timeout = 300 if recover and data.get("browser_stop") else 110
        async with asyncio.timeout(timeout), asyncio.TaskGroup() as group:
            worker = group.create_task(daemon.run_daemon(args))
            group.create_task(_watch(args, data, market, observed, recover))
        assert worker.result() == 0 and not args.ready_file.exists()
