"""Independent venue observations must cover the retired source floor."""

import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from custos_toolkit.contracts.strategy_execution import canonical_json_bytes

from custos.local.prepared_handoff import PlatformHandoffTrustV1, verify_prepared_handoff_receipt
from tests.test_local_production_preflight import flat_wallet as flat_wallet


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "before_stop",
        "old_public_time",
        "queued",
        "different_snapshot",
        "signer",
        "still_registered",
    ],
)
def test_independent_flat_observation_checks_source_and_old_session(flat_wallet, fault):
    from custos.core.runtime_handoff import SourceSessionWitness, SourceStopWitness
    from custos.engines.nautilus.production_handoff import check_handoff_venue_observation
    from custos.engines.nautilus.production_preflight import flat_public_account_digest

    old = "0x" + "b" * 40
    source = SourceStopWitness(
        checkpoint=SourceSessionWitness(
            session_address=old,
            journal_id=uuid4(),
            checkpoint_revision=3,
            account_snapshot_keccak256="0x" + "1" * 64,
            source_block=100,
            source_timestamp=1000,
        ),
        trading_covered_block=100,
    )
    flat_wallet["indexedThroughBlock"] = 99 if fault == "before_stop" else 101
    flat_wallet["indexedThroughTimestamp"] = 999 if fault == "old_public_time" else 1003
    if fault == "still_registered":
        flat_wallet["sessionKeys"].append([old, "8000"])
    native = SimpleNamespace(
        account_source_healthy=True,
        reconciliation_complete=True,
        account_material_keccak256=flat_public_account_digest(flat_wallet)
        if fault != "different_snapshot"
        else "0x" + "c" * 64,
        source_block=101,
        source_timestamp=1003,
        trading_covered_block=101,
        session_key_address=old if fault == "signer" else None,
        positions=(),
        pending_client_order_ids=(),
        venue_operation_intent_ids=(),
        locked_raw=0,
        queued_raw=1 if fault == "queued" else 0,
        queue_node_count=0,
        consumable_debt_raw=0,
    )
    arguments = (source, (source.checkpoint,), native, flat_wallet)
    if fault not in (None, "still_registered"):
        with pytest.raises(ValueError, match="handoff"):
            check_handoff_venue_observation(*arguments, maximum_age=15, now=1004)
    else:
        reply = check_handoff_venue_observation(*arguments, maximum_age=15, now=1004)
        assert reply["venue_flat"] is True
        assert reply["old_sessions_absent_from_venue"] is (fault is None)
        assert reply["source_stop_block"] == 100
        assert reply["venue_source_block"] == 101


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", [None, "chain_registered", "venue_registered", "before_retirement", "source_changed"]
)
async def test_platform_return_reobserves_the_exact_retired_session(
    flat_wallet, monkeypatch, fault
):
    from dataclasses import replace

    from custos.core.platform_papertrade_stop import PlatformPapertradeStopWitness
    from custos.core.runtime_handoff import SourceSessionWitness, SourceStopWitness
    from custos.engines.nautilus import production_handoff as handoff
    from custos.engines.nautilus.production_handoff_chain import FinalizedSessionObservation
    from custos.engines.nautilus.production_preflight import flat_public_account_digest
    from tests.test_runtime_authority import account

    venue_account = account()
    session = "0x" + "b" * 40
    witness = PlatformPapertradeStopWitness(
        deployment_instance_id=uuid4(),
        owner_id=uuid4(),
        process_epoch=2,
        store_id=uuid4(),
        store_sequence=18,
        account_scope=venue_account.scope_digest,
        handoff_commit_sha256="a" * 64,
        stop_fingerprint="c" * 64,
        stop_generation=2,
        stopped_at_unix=1002,
        flat=SourceStopWitness(
            SourceSessionWitness(session, uuid4(), 9, "0x" + "d" * 64, 100, 1000), 101
        ),
    )
    platform, store, stop = object(), object(), object()
    context = SimpleNamespace(
        authority=SimpleNamespace(trading_mode="live"),
        spec={
            "connector": "papertrade",
            "nautilus_config": {
                "venue": {
                    "chain_id": venue_account.chain_id,
                    "exchange": venue_account.exchange,
                    "wallet_address": venue_account.wallet_address,
                }
            },
        },
    )
    calls = []

    def verify_source(*args):
        assert args == (platform, store, context, stop)
        calls.append("source")
        if calls.count("source") == 2 and fault == "source_changed":
            return replace(witness, process_epoch=3)
        return witness

    def chain(selected, *, addresses, minimum_block, minimum_timestamp, maximum_age):
        assert selected == venue_account and addresses == {session}
        assert (minimum_block, minimum_timestamp, maximum_age) == (101, 1002, 15)
        calls.append("chain")
        return FinalizedSessionObservation(
            102,
            "0x" + "f" * 64,
            1001 if fault == "before_retirement" else 1003,
            fault != "chain_registered",
        )

    async def venue(selected, maximum_age, *, quiet_stdout):
        assert selected == venue_account and maximum_age == 15 and quiet_stdout
        calls.append("venue")
        flat_wallet["indexedThroughBlock"] = 103
        flat_wallet["indexedThroughTimestamp"] = 1004
        if fault == "venue_registered":
            flat_wallet["sessionKeys"].append([session, "8000"])
        return SimpleNamespace(
            account_source_healthy=True,
            reconciliation_complete=True,
            account_material_keccak256=flat_public_account_digest(flat_wallet),
            source_block=103,
            source_timestamp=1004,
            trading_covered_block=103,
            session_key_address=None,
            positions=(),
            pending_client_order_ids=(),
            venue_operation_intent_ids=(),
            locked_raw=0,
            queued_raw=0,
            queue_node_count=0,
            consumable_debt_raw=0,
        ), flat_wallet

    monkeypatch.setattr(handoff, "_require_direct_connection", lambda: None)
    monkeypatch.setattr(handoff, "time", SimpleNamespace(time=lambda: 1005))
    monkeypatch.setattr(handoff, "observe_old_sessions_on_chain", chain)
    monkeypatch.setattr(handoff, "observe_readonly_account", venue)
    guard = SimpleNamespace(verify_platform_return_source=verify_source)
    observation = handoff.observe_platform_return_venue(
        guard, platform, store, context, stop, maximum_age=15
    )
    if fault is None:
        source, flat = await observation
        assert source == witness and flat.finalized_block == 102 and flat.public_block == 103
        assert calls == ["source", "chain", "venue", "source"]
    else:
        with pytest.raises(ValueError, match="platform return"):
            await observation
        assert calls[:2] == ["source", "chain"]


@pytest.mark.parametrize(
    ("command", "extra", "chain", "record"),
    [
        ("production-handoff-check", [], False, False),
        ("production-handoff-check", ["--chain-check"], True, False),
        ("production-handoff-verify-flat", ["--permit", "/source-permit"], False, True),
    ],
)
def test_handoff_cli_explicitly_selects_chain_check(
    monkeypatch, capsys, command, extra, chain, record
):
    import json

    from custos.cli.subcommands import main
    from custos.engines.nautilus import production_handoff
    from custos.local import production_identity

    profile = object()
    monkeypatch.setattr(production_identity, "load_production_service_identity", lambda: profile)
    monkeypatch.setattr(production_identity, "read_system_file", lambda path: path.name.encode())

    async def observe(protected_profile, manifest, *, chain_check, source_permit_bytes):
        assert protected_profile is profile
        assert manifest == b"manifest"
        assert chain_check is chain
        assert source_permit_bytes == (b"source-permit" if record else None)
        return {"venue_flat": True, "chain_checked": chain_check, "record_flat": record}

    monkeypatch.setattr(production_handoff, "observe_handoff_venue", observe)
    assert main(["local", command, "--run-manifest", "/manifest", *extra]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "venue_flat": True,
        "chain_checked": chain,
        "record_flat": record,
    }


@pytest.mark.asyncio
async def test_flat_confirmation_requires_the_fixed_runner_before_opening_storage(monkeypatch):
    import sys

    from custos.engines.nautilus import production_handoff as handoff

    wheel = object()
    monkeypatch.setitem(
        sys.modules,
        "nautilus_trader.adapters.papertrade",
        SimpleNamespace(PapertradeExecutionClientFactory=object),
    )
    monkeypatch.setattr(handoff, "_require_direct_connection", lambda: None)
    monkeypatch.setattr(handoff, "parse_local_manifest", lambda raw: SimpleNamespace(account=None))
    monkeypatch.setattr(handoff, "_account_from_factory", lambda *_: None)
    monkeypatch.setattr(
        handoff, "open_production_registry", lambda *_, **__: pytest.fail("opened storage")
    )

    def measure(spec, distribution, package):
        assert (spec, distribution, package) == (wheel, "custos-runner", "custos")
        raise ValueError("wheel does not match")

    monkeypatch.setattr(handoff, "measure_installed_python_wheel", measure)
    with pytest.raises(ValueError, match="wheel does not match"):
        await handoff.observe_handoff_venue(
            SimpleNamespace(runner=wheel), b"", source_permit_bytes=b"historical permit"
        )


def test_flat_confirmation_binds_the_exact_historical_permit_to_the_original_manifest(tmp_path):
    import hashlib

    from custos.engines.nautilus.production_handoff import _require_original_permit
    from custos.local.authorization import sign_local_permit
    from tests.test_local_permit import materials

    manifest, permit, key, _, args = materials(tmp_path)
    raw = args["signed_permit_bytes"]
    source = SimpleNamespace(
        permit_digest=hashlib.sha256(raw).hexdigest(),
        request=SimpleNamespace(
            account_scope=permit.account_scope,
            source_run_id=permit.run_id,
            source_epoch=permit.authorization_epoch,
            control_registry_id=permit.control_registry_id,
            source_control="local",
        ),
    )
    _require_original_permit(source, manifest, raw)
    data_policy = manifest.data_policy.model_copy(update={"max_account_age_seconds": 86400})
    changed = manifest.model_copy(update={"data_policy": data_policy})
    reissued = sign_local_permit(permit.model_copy(update={"permit_id": uuid4()}), key)
    with pytest.raises(ValueError, match="original registered"):
        _require_original_permit(source, changed, raw)
    with pytest.raises(ValueError, match="original registered"):
        _require_original_permit(source, manifest, reissued)


def test_handoff_export_cli_outputs_the_exact_bytes(monkeypatch, capsys):
    from custos.cli.subcommands import main
    from custos.engines.nautilus import production_handoff
    from custos.local import production_identity

    profile = object()
    boundary = b'{"schema_version":1}'
    monkeypatch.setattr(production_identity, "load_production_service_identity", lambda: profile)
    monkeypatch.setattr(production_identity, "read_system_file", lambda path: path.name.encode())

    def export(supplied, manifest, permit):
        assert supplied is profile and manifest == b"manifest" and permit == b"permit"
        return boundary

    monkeypatch.setattr(production_handoff, "export_handoff_source_boundary", export)
    assert (
        main(
            [
                "local",
                "production-handoff-export",
                "--run-manifest",
                "/manifest",
                "--permit",
                "/permit",
            ]
        )
        == 0
    )
    assert capsys.readouterr().out.encode() == boundary


def test_platform_return_source_cli_passes_only_protected_scope(monkeypatch, capsys):
    from custos.cli.subcommands import main
    from custos.engines.nautilus import production_handoff
    from custos.local import production_identity

    profile = SimpleNamespace(management_private_key=Path("/management-key"))
    instance = uuid4()
    guards = []
    monkeypatch.setattr(production_identity, "load_production_service_identity", lambda: profile)
    monkeypatch.setattr(production_identity, "read_system_file", lambda path: path.name.encode())
    monkeypatch.setattr(production_identity, "require_inaccessible_signer", guards.append)

    async def export(supplied, *, deployment_instance_id, manifest_bytes, trust_bytes):
        assert supplied is profile and deployment_instance_id == instance
        assert (manifest_bytes, trust_bytes) == (b"manifest", b"platform-handoff-trust.json")
        return b'{"signature":"fixture"}'

    monkeypatch.setattr(production_handoff, "export_production_platform_return_source", export)
    assert (
        main(
            [
                "local",
                "production-handoff-export-return-source",
                "--deployment-instance-id",
                str(instance),
                "--run-manifest",
                "/manifest",
            ]
        )
        == 0
    )
    assert guards == [profile.management_private_key]
    assert capsys.readouterr().out.encode() == b'{"signature":"fixture"}'


def test_platform_return_commit_cli_reads_the_signed_grant_without_overrides(
    tmp_path, monkeypatch, capsys
):
    from custos.cli.subcommands import main
    from custos.engines.nautilus import production_handoff
    from custos.local import production_identity

    profile = SimpleNamespace(management_private_key=Path("/management-key"))
    grant = tmp_path / "return-authorization.json"
    grant.write_bytes(b"exact fixture grant")
    guards = []
    monkeypatch.setattr(production_identity, "load_production_service_identity", lambda: profile)
    monkeypatch.setattr(production_identity, "read_system_file", lambda path: path.name.encode())
    monkeypatch.setattr(production_identity, "require_inaccessible_signer", guards.append)

    async def commit(supplied, *, manifest_bytes, permit_bytes, trust_bytes, authorization_bytes):
        assert supplied is profile
        assert (manifest_bytes, permit_bytes, trust_bytes, authorization_bytes) == (
            b"manifest",
            b"permit",
            b"platform-handoff-trust.json",
            b"exact fixture grant",
        )
        return {"status": "platform_return_committed", "execution_enabled": False}

    monkeypatch.setattr(production_handoff, "commit_production_platform_return", commit)
    assert (
        main(
            [
                "local",
                "production-handoff-return-commit",
                "--run-manifest",
                "/manifest",
                "--permit",
                "/permit",
                "--return-authorization",
                str(grant),
            ]
        )
        == 0
    )
    assert guards == [profile.management_private_key]
    assert json.loads(capsys.readouterr().out) == {
        "status": "platform_return_committed",
        "execution_enabled": False,
    }


def test_read_only_runner_outbox_does_not_initialize_missing_storage(tmp_path):
    from custos.core.runner_fact import RunnerFactOutbox

    path = tmp_path / "missing" / "runner.sqlite3"
    with pytest.raises(FileNotFoundError):
        RunnerFactOutbox(path, read_only=True)
    assert not path.parent.exists()


def test_prepared_handoff_cli_uses_fixed_host_trust_and_original_material(
    tmp_path, monkeypatch, capsys
):
    import json

    from custos.cli.subcommands import main
    from custos.engines.nautilus import production_handoff
    from custos.local import production_identity

    receipt = tmp_path / "received.json"
    receipt.write_bytes(b"signed receipt")
    profile = object()
    monkeypatch.setattr(production_identity, "load_production_service_identity", lambda: profile)
    monkeypatch.setattr(production_identity, "read_system_file", lambda path: path.name.encode())

    def verify(identity, *, manifest_bytes, permit_bytes, trust_bytes, receipt_bytes):
        assert identity is profile
        assert (manifest_bytes, permit_bytes) == (b"manifest", b"permit")
        assert trust_bytes == b"platform-handoff-trust.json"
        assert receipt_bytes == b"signed receipt"
        return {"status": "handoff_prepared_receipt_verified", "execution_enabled": False}

    monkeypatch.setattr(
        production_handoff, "verify_production_prepared_handoff", verify, raising=False
    )
    assert (
        main(
            [
                "local",
                "production-handoff-verify-prepared",
                "--run-manifest",
                "/manifest",
                "--permit",
                "/permit",
                "--prepared-receipt",
                str(receipt),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {
        "status": "handoff_prepared_receipt_verified",
        "execution_enabled": False,
    }


@pytest.fixture
def prepared_receipt():
    fixture = Path(__file__).with_name("fixtures") / "runtime_handoff_prepared_receipt_v1.json"
    vector = json.loads(fixture.read_bytes())
    envelope = vector["receipt"]
    encoded = envelope["document_bytes"]
    document = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    trust = PlatformHandoffTrustV1.model_validate(
        {
            "schema_version": 1,
            "public_key_hex": vector["verification_key_hex"],
            "key_id": envelope["signature_key_id"],
            "tenant_id": document["target_descriptor"]["tenant_id"],
            "runner_id": document["target_descriptor"]["target_runner_id"],
        }
    )
    return envelope, document, trust, canonical_json_bytes(vector["source_boundary"])


def test_crucible_http_receipt_verifies_against_exact_local_boundary(prepared_receipt):
    envelope, document, trust, boundary = prepared_receipt
    assert hashlib.sha256(boundary).hexdigest() == document["source_boundary_sha256"]
    result = verify_prepared_handoff_receipt(
        json.dumps(envelope, indent=2).encode(), trust, boundary, now=document["issued_at_unix"]
    )
    assert result.model_dump(mode="json") == document


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("key_id", "trusted signing key"),
        ("key", "signature is invalid"),
        ("tenant", "tenant and host runner"),
        ("runner", "tenant and host runner"),
        ("future", "validity window"),
        ("expired", "validity window"),
        ("source", "stored source boundary"),
        ("encoding", "noncanonical base64url"),
        ("document_digest", "document digest differs"),
        ("extra_field", "extra"),
    ],
)
def test_prepared_receipt_refuses_wrong_authority_or_evidence(prepared_receipt, fault, message):
    envelope, document, trust, boundary = prepared_receipt
    now = document["issued_at_unix"]
    if fault == "key_id":
        trust = trust.model_copy(update={"key_id": "other-key"})
    elif fault == "key":
        trust = trust.model_copy(update={"public_key_hex": "01" * 32})
    elif fault == "tenant":
        trust = trust.model_copy(update={"tenant_id": "other-tenant"})
    elif fault == "runner":
        trust = trust.model_copy(update={"runner_id": uuid4()})
    elif fault == "future":
        now -= 1
    elif fault == "expired":
        now = document["expires_at_unix"]
    elif fault == "source":
        boundary += b"\n"
    elif fault == "encoding":
        envelope["signature"] += "="
    elif fault == "document_digest":
        envelope["document_sha256"] = "a" * 64
    elif fault == "extra_field":
        envelope["unrecognized"] = True
    with pytest.raises(ValueError, match=message):
        verify_prepared_handoff_receipt(canonical_json_bytes(envelope), trust, boundary, now=now)


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("too_long", "validity window"),
        ("bad_descriptor_digest", "target description digest"),
        ("different_transfer", "stored transfer"),
        ("noncanonical_document", "noncanonical|not exact canonical"),
    ],
)
def test_even_a_valid_signature_cannot_replace_target_or_lifetime(prepared_receipt, fault, message):
    envelope, document, trust, boundary = prepared_receipt
    if fault == "too_long":
        document["expires_at_unix"] = document["issued_at_unix"] + 121
    elif fault == "bad_descriptor_digest":
        document["target_descriptor_sha256"] = "b" * 64
    elif fault == "different_transfer":
        descriptor = document["target_descriptor"]
        descriptor["transfer_id"] = str(uuid4())
        document["target_descriptor_sha256"] = hashlib.sha256(
            canonical_json_bytes(descriptor)
        ).hexdigest()
    raw_document = canonical_json_bytes(document)
    if fault == "noncanonical_document":
        raw_document += b"\n"
    message_bytes = (
        b"CRUCIBLE-RUNTIME-HANDOFF-PREPARED-V1\x00"
        + len(raw_document).to_bytes(8, "big")
        + raw_document
    )
    # The deterministic signing seed from the isolated Crucible HTTP fixture.
    signature = Ed25519PrivateKey.from_private_bytes(bytes([13]) * 32).sign(message_bytes)
    envelope["signature"] = base64.urlsafe_b64encode(signature).decode().rstrip("=")
    envelope["document_bytes"] = base64.urlsafe_b64encode(raw_document).decode().rstrip("=")
    envelope["document_sha256"] = hashlib.sha256(raw_document).hexdigest()
    with pytest.raises(ValueError, match=message):
        verify_prepared_handoff_receipt(
            canonical_json_bytes(envelope), trust, boundary, now=document["issued_at_unix"]
        )


def test_prepared_handoff_service_uses_the_read_only_source_export(prepared_receipt, monkeypatch):
    from custos.engines.nautilus import production_handoff

    envelope, document, trust, boundary = prepared_receipt
    profile = object()

    def export(identity, manifest, permit):
        assert identity is profile and (manifest, permit) == (b"manifest", b"permit")
        return boundary

    monkeypatch.setattr(production_handoff, "export_handoff_source_boundary", export)
    monkeypatch.setattr(
        production_handoff.time, "time_ns", lambda: document["issued_at_unix"] * 10**9
    )
    report = production_handoff.verify_production_prepared_handoff(
        profile,
        manifest_bytes=b"manifest",
        permit_bytes=b"permit",
        trust_bytes=trust.canonical_bytes(),
        receipt_bytes=canonical_json_bytes(envelope),
    )
    assert report["status"] == "handoff_prepared_receipt_verified"
    assert report["execution_enabled"] is False
    assert report["source_boundary_sha256"] == document["source_boundary_sha256"]
    assert (
        report["target_deployment_instance_id"]
        == document["target_descriptor"]["target_deployment_instance_id"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "chain_session", "venue_session", "position", "expired"])
async def test_ownership_commit_holds_original_lock_for_both_venue_reads(
    tmp_path, monkeypatch, prepared_receipt, flat_wallet, fault
):
    import sys
    from dataclasses import replace

    from custos.core.local_runtime_state import RuntimeAuthorityRegistry
    from custos.core.runtime_handoff import RuntimeHandoffRequest, SourceStopWitness
    from custos.engines.nautilus import production_handoff as handoff
    from custos.engines.nautilus.production_handoff_chain import FinalizedSessionObservation
    from tests.test_local_permit import materials
    from tests.test_local_runtime_state import probe, stores
    from tests.test_runtime_handoff import flat_witness, session_witness

    manifest, _, _, _, arguments = materials(tmp_path)
    signed_permit = arguments["signed_permit_bytes"]
    owner = manifest.account_identity
    registry = RuntimeAuthorityRegistry.open(tmp_path / "control", identity_probe=probe)
    envelope, document, trust, _ = prepared_receipt
    target = document["target_descriptor"]
    transfer_id, target_id = uuid4(), uuid4()
    target.update(
        transfer_id=str(transfer_id),
        target_deployment_instance_id=str(target_id),
        control_registry_id=str(registry.registry_id),
        source_run_id=str(manifest.run_id),
        source_epoch=1,
        account_scope=owner.scope_digest,
    )
    target_digest = hashlib.sha256(canonical_json_bytes(target)).hexdigest()
    request = RuntimeHandoffRequest(
        transfer_id=transfer_id,
        control_registry_id=registry.registry_id,
        account_scope=owner.scope_digest,
        source_run_id=manifest.run_id,
        source_control="local",
        source_epoch=1,
        target_run_id=target_id,
        target_control="platform",
        target_descriptor_sha256=target_digest,
    )
    with registry.claim(
        owner,
        run_id=manifest.run_id,
        permit_digest=hashlib.sha256(signed_permit).hexdigest(),
        expected_authorization_epoch=0,
        stores=stores(tmp_path / "run"),
    ) as lease:
        selected = session_witness(lease)
        lease.record_source_session(selected)
        lease.begin_handoff_drain(request, freeze=lambda: None)
        lease.retire(
            handoff_stop=SourceStopWitness(
                checkpoint=replace(selected, source_block=103, source_timestamp=205),
                trading_covered_block=104,
            )
        )

    now = 210
    monkeypatch.setattr(handoff.time, "time", lambda: now)
    monkeypatch.setattr(handoff.time, "time_ns", lambda: now * 10**9)
    source = registry.read_handoff_source(owner)
    before = registry.read(owner)
    with registry.account_guard(owner) as guard:
        guard.record_verified_flat(source, before, flat_witness(), maximum_age=15)
    boundary = registry.read_handoff_source_boundary(owner, source)
    document.update(
        issued_at_unix=208,
        expires_at_unix=211,
        target_descriptor_sha256=target_digest,
        source_boundary_sha256=hashlib.sha256(boundary).hexdigest(),
    )
    raw = canonical_json_bytes(document)
    signing_key = Ed25519PrivateKey.from_private_bytes(bytes([13]) * 32)
    signature = signing_key.sign(
        b"CRUCIBLE-RUNTIME-HANDOFF-PREPARED-V1\x00" + len(raw).to_bytes(8, "big") + raw
    )
    envelope.update(
        document_bytes=base64.urlsafe_b64encode(raw).decode().rstrip("="),
        document_sha256=hashlib.sha256(raw).hexdigest(),
        signature=base64.urlsafe_b64encode(signature).decode().rstrip("="),
    )
    receipt_bytes = canonical_json_bytes(envelope)
    monkeypatch.setitem(
        sys.modules,
        "nautilus_trader.adapters.papertrade",
        SimpleNamespace(PapertradeExecutionClientFactory=object),
    )
    monkeypatch.setattr(handoff, "_require_direct_connection", lambda: None)
    monkeypatch.setattr(handoff, "measure_installed_python_wheel", lambda *_: None)
    monkeypatch.setattr(handoff, "system_path", lambda path: path)
    monkeypatch.setattr(handoff, "_account_from_factory", lambda *_: owner)
    monkeypatch.setattr(
        handoff,
        "open_production_registry",
        lambda _, *, read_only=False: RuntimeAuthorityRegistry.open(
            registry.root, identity_probe=probe, read_only=read_only
        ),
    )

    def assert_held():
        assert registry.observe(owner).lock_state == "held"
        assert registry.read_handoff_commit(owner) is None

    async def measure(*_, **__):
        assert_held()

    async def observe_chain(*args):
        assert_held()
        assert args[:4] == (owner, source, 106, 207)
        return FinalizedSessionObservation(108, "0x" + "e" * 64, 209, fault != "chain_session")

    async def observe_readonly(*_):
        nonlocal now
        assert_held()
        assert fault != "chain_session"
        flat_wallet.update(indexedThroughBlock=110, indexedThroughTimestamp=210)
        if fault == "venue_session":
            flat_wallet["sessionKeys"].append([selected.session_address, "8000"])
        native = SimpleNamespace(
            account_source_healthy=True,
            reconciliation_complete=True,
            source_block=109,
            trading_covered_block=109,
            source_timestamp=210,
            session_key_address=None,
            positions=("occupied",) if fault == "position" else (),
            pending_client_order_ids=(),
            venue_operation_intent_ids=(),
            locked_raw=0,
            queued_raw=0,
            queue_node_count=0,
            consumable_debt_raw=0,
            account_material_keccak256=handoff.flat_public_account_digest(flat_wallet),
        )
        if fault == "expired":
            now = 212
        return native, flat_wallet

    monkeypatch.setattr(handoff, "measure_native_runtime_archive", measure)
    monkeypatch.setattr(handoff, "_observe_chain", observe_chain)
    monkeypatch.setattr(handoff, "observe_readonly_account", observe_readonly)
    profile = SimpleNamespace(
        runner=object(),
        nautilus=SimpleNamespace(path=Path("/engine"), sha256="f" * 64, version="fixture"),
    )
    inputs = dict(
        manifest_bytes=manifest.canonical_bytes(),
        permit_bytes=signed_permit,
        trust_bytes=trust.canonical_bytes(),
        receipt_bytes=receipt_bytes,
    )
    if fault is not None:
        with pytest.raises((ValueError, RuntimeError)):
            await handoff.commit_production_handoff(profile, **inputs)
        assert registry.read_handoff_commit(owner) is None
        monkeypatch.setattr(
            handoff, "read_production_handoff_principal", lambda _: pytest.fail("opened vault")
        )
        with pytest.raises(ValueError, match="has not been committed"):
            handoff.export_signed_handoff_commit(
                profile,
                manifest_bytes=inputs["manifest_bytes"],
                permit_bytes=inputs["permit_bytes"],
                trust_bytes=inputs["trust_bytes"],
            )
    else:
        report = await handoff.commit_production_handoff(profile, **inputs)
        assert report["status"] == "handoff_control_committed"
        assert report["execution_enabled"] is False
        assert registry.read_handoff_commit(owner).flat.finalized_block == 108
        now = 1000
        assert await handoff.commit_production_handoff(profile, **inputs) == report
        with pytest.raises(ValueError, match="another prepared receipt"):
            await handoff.commit_production_handoff(
                profile, **(inputs | {"receipt_bytes": receipt_bytes + b"\n"})
            )
        _check_signed_commit_export(profile, inputs, registry, owner, trust, now, monkeypatch)
        await _check_signed_opening_export(
            profile, inputs, registry, owner, trust, now, flat_wallet, monkeypatch
        )
    assert registry.read(owner) == before
    assert registry.observe(owner).lock_state == "free"


def _check_signed_commit_export(profile, inputs, registry, owner, trust, now, monkeypatch):
    from dataclasses import replace
    from datetime import UTC, datetime

    from cryptography.exceptions import InvalidSignature

    from custos.core.machine_credential_vault import (
        MachineCredential,
        MachineCredentialError,
        generate_machine_identity,
    )
    from custos.engines.nautilus import production_handoff as handoff

    key, key_id = generate_machine_identity()
    machine = MachineCredential(
        tenant_id=trust.tenant_id,
        runner_id=trust.runner_id,
        credential_id=uuid4(),
        credential_version=3,
        credential_valid_until=datetime.fromtimestamp(now + 1, UTC),
        machine_key_id=key_id,
        machine_credential="rkc1.test-machine-only",
        private_key_bytes=key.private_bytes_raw(),
    )
    args = {name: inputs[name] for name in ("manifest_bytes", "permit_bytes", "trust_bytes")}
    monkeypatch.setattr(handoff, "read_production_handoff_principal", lambda _: machine)
    original = registry.read_handoff_commit(owner).canonical_payload().encode()
    before = registry.path.read_bytes()
    payload = handoff.export_signed_handoff_commit(profile, **args)

    envelope = json.loads(payload)
    assert envelope["signature_profile"] == "custos-runtime-handoff-commit-v1-exact-bytes"
    assert canonical_json_bytes(envelope) == payload
    encoded = envelope["document_bytes"]
    document_bytes = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    assert hashlib.sha256(document_bytes).hexdigest() == envelope["document_sha256"]
    signature = base64.urlsafe_b64decode(envelope["signature"] + "==")
    message = (
        b"CUSTOS-RUNTIME-HANDOFF-COMMIT-V1\x00"
        + len(document_bytes).to_bytes(8, "big")
        + document_bytes
    )
    key.public_key().verify(signature, message)
    with pytest.raises(InvalidSignature):
        key.public_key().verify(signature, message + b"\n")
    document = json.loads(document_bytes)
    assert document["schema_version"] == "alephain.custos.runtime-handoff-commit.v1"
    assert document["runner_id"] == str(trust.runner_id)
    assert document["tenant_id"] == trust.tenant_id
    assert document["credential_id"] == str(machine.credential_id)
    assert document["credential_version"] == 3
    assert document["machine_key_id"] == key_id
    assert document["issued_at_unix"] == now
    assert canonical_json_bytes(document["receipt"]) == original
    assert document["receipt_sha256"] == hashlib.sha256(original).hexdigest()
    assert machine.machine_credential.encode() not in payload + document_bytes
    assert key.private_bytes_raw() not in payload + document_bytes
    assert registry.path.read_bytes() == before

    for other in (replace(machine, runner_id=uuid4()), replace(machine, tenant_id="wrong-tenant")):
        monkeypatch.setattr(
            handoff, "read_production_handoff_principal", lambda _, principal=other: principal
        )
        with pytest.raises(ValueError, match="committed tenant and target runner"):
            handoff.export_signed_handoff_commit(profile, **args)
    monkeypatch.setattr(handoff, "read_production_handoff_principal", lambda _: machine)
    monkeypatch.setattr(handoff.time, "time_ns", lambda: (now + 1) * 10**9)
    with pytest.raises(MachineCredentialError, match="expired"):
        handoff.export_signed_handoff_commit(profile, **args)


async def _check_signed_opening_export(
    profile, inputs, registry, owner, trust, now, wallet, monkeypatch
):
    from datetime import UTC, datetime

    from cryptography.exceptions import InvalidSignature

    from custos.core.machine_credential_vault import MachineCredential, generate_machine_identity
    from custos.engines.nautilus import production_handoff as handoff
    from custos.engines.nautilus.production_handoff_chain import FinalizedSessionObservation

    source = registry.read_handoff_source(owner)
    receipt = registry.read_handoff_commit(owner, expected_source=source)
    key, key_id = generate_machine_identity()
    machine = MachineCredential(
        tenant_id=trust.tenant_id,
        runner_id=trust.runner_id,
        credential_id=uuid4(),
        credential_version=3,
        credential_valid_until=datetime.fromtimestamp(now + 3, UTC),
        machine_key_id=key_id,
        machine_credential="rkc1.test-machine-opening",
        private_key_bytes=key.private_bytes_raw(),
    )
    calls = []

    def assert_held():
        assert registry.observe(owner).lock_state == "held"
        assert registry.read_handoff_commit(owner) == receipt

    async def measure(*_, **__):
        assert_held()
        calls.append("verified_artifact")

    async def chain(account, actual_source, block, stamp, age):
        assert_held()
        assert (account, actual_source, block, stamp, age) == (
            owner,
            source,
            receipt.flat.finalized_block,
            receipt.flat.finalized_timestamp,
            15,
        )
        calls.append("read_chain")
        return FinalizedSessionObservation(111, "0x" + "d" * 64, now - 1, True)

    async def read(account, age, *, quiet_stdout):
        assert_held()
        assert (account, age, quiet_stdout) == (owner, 15, True)
        calls.append("read_account")
        raw_balance = "1000000000000000000001"
        public = dict(
            wallet,
            indexedThroughBlock=113,
            indexedThroughTimestamp=now,
            balance=raw_balance,
            funds={**wallet["funds"], "availableBalance": raw_balance},
            paper={"balance": "900", "staked": "10", "pendingBase": "20", "rewardDebt": "30"},
        )
        native = SimpleNamespace(
            account_source_healthy=True,
            reconciliation_complete=True,
            source_block=112,
            trading_covered_block=113,
            source_timestamp=now,
            session_key_address=None,
            positions=(),
            pending_client_order_ids=(),
            venue_operation_intent_ids=(),
            locked_raw=0,
            queued_raw=0,
            queue_node_count=0,
            consumable_debt_raw=0,
            balance_raw=int(raw_balance),
            journal=SimpleNamespace(store_id=uuid4()),
            checkpoint_revision=3,
            account_snapshot_keccak256="0x" + "b" * 64,
            account_material_keccak256=handoff.flat_public_account_digest(public),
        )
        return native, public

    def load_machine(_):
        assert_held()
        calls.append("opened_machine_vault")
        return machine

    monkeypatch.setattr(handoff.time, "time_ns", lambda: now * 10**9)
    monkeypatch.setattr(handoff, "measure_native_runtime_archive", measure)
    monkeypatch.setattr(handoff, "_observe_chain", chain)
    monkeypatch.setattr(handoff, "observe_readonly_account", read)
    monkeypatch.setattr(handoff, "read_production_handoff_principal", load_machine)
    args = {name: inputs[name] for name in ("manifest_bytes", "permit_bytes", "trust_bytes")}
    before = registry.path.read_bytes()
    payload = await handoff.export_signed_opening_observation(profile, **args)
    assert registry.observe(owner).lock_state == "free"
    assert registry.path.read_bytes() == before
    assert calls == ["verified_artifact", "read_chain", "read_account", "opened_machine_vault"]

    envelope = json.loads(payload)
    assert canonical_json_bytes(envelope) == payload
    assert (
        envelope["signature_profile"] == "custos-runtime-handoff-opening-observation-v1-exact-bytes"
    )
    encoded = envelope["document_bytes"]
    document_bytes = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    assert hashlib.sha256(document_bytes).hexdigest() == envelope["document_sha256"]
    signature = base64.urlsafe_b64decode(envelope["signature"] + "==")
    framed = len(document_bytes).to_bytes(8, "big") + document_bytes
    key.public_key().verify(
        signature, b"CUSTOS-RUNTIME-HANDOFF-OPENING-OBSERVATION-V1\x00" + framed
    )
    with pytest.raises(InvalidSignature):
        key.public_key().verify(signature, b"CUSTOS-RUNTIME-HANDOFF-COMMIT-V1\x00" + framed)
    document = json.loads(document_bytes)
    assert (
        document["receipt_sha256"]
        == hashlib.sha256(receipt.canonical_payload().encode()).hexdigest()
    )
    assert document["transfer_id"] == str(receipt.request.transfer_id)
    assert document["target_deployment_instance_id"] == str(receipt.request.target_run_id)
    assert document["deployment_spec_sha256"] == receipt.prepared.deployment_spec_sha256
    assert document["target_authorization_epoch"] == receipt.target_authorization_epoch
    assert document["target_generation"] == 1
    assert document["expires_at_unix"] == now + 3
    assert document["flat"]["finalized_block"] == 111
    cash = document["settlement_cash"]
    assert cash["amount"] == "1000.000000000000000001"
    assert cash["currency"] == "USDC"
    assert cash["native_checkpoint_revision"] == 3
    assert cash["native_account_snapshot_keccak256"] == "0x" + "b" * 64
    assert cash["paper"] == {
        "balance": "900",
        "staked": "10",
        "pending_base": "20",
        "reward_debt": "30",
    }
    assert machine.machine_credential.encode() not in payload + document_bytes

    def stale_machine_read(_):
        assert_held()
        monkeypatch.setattr(handoff.time, "time", lambda: now + 15)
        return machine

    with monkeypatch.context() as patch:
        patch.setattr(handoff, "read_production_handoff_principal", stale_machine_read)
        with pytest.raises(ValueError, match="expired before recording"):
            await handoff.export_signed_opening_observation(profile, **args)
    monkeypatch.setattr(handoff.time, "time", lambda: now)
    assert registry.observe(owner).lock_state == "free"

    lock = registry.root / f"{owner.scope_digest}.lock"
    original = lock.with_suffix(".original")

    def substitute_lock(_):
        assert_held()
        lock.rename(original)
        lock.touch(mode=0o600)
        return machine

    with monkeypatch.context() as patch:
        patch.setattr(handoff, "read_production_handoff_principal", substitute_lock)
        try:
            with pytest.raises(ValueError, match="lock path no longer names"):
                await handoff.export_signed_opening_observation(profile, **args)
        finally:
            original.replace(lock)
    assert registry.observe(owner).lock_state == "free"
    assert registry.path.read_bytes() == before


def test_production_handoff_vault_decrypts_the_existing_enrollment_layout(tmp_path, monkeypatch):
    import shutil
    import subprocess
    from datetime import UTC, datetime, timedelta

    from custos.core.machine_credential_vault import (
        MachineCredential,
        MachineCredentialVault,
        generate_machine_identity,
    )
    from custos.local import production_vault

    age = shutil.which("age-keygen")
    sops = shutil.which("sops")
    if age is None or sops is None:
        pytest.skip("age-keygen and SOPS are required for the encrypted vault fixture")
    identity = tmp_path / "age-key.txt"
    subprocess.run([age, "-o", str(identity)], check=True, capture_output=True)
    recipient = subprocess.run(
        [age, "-y", str(identity)], check=True, capture_output=True, text=True
    ).stdout.strip()
    key, key_id = generate_machine_identity()
    machine = MachineCredential(
        tenant_id="test-tenant",
        runner_id=uuid4(),
        credential_id=uuid4(),
        credential_version=1,
        credential_valid_until=datetime.now(UTC) + timedelta(hours=1),
        machine_key_id=key_id,
        machine_credential="rkc1.test-machine-only",
        private_key_bytes=key.private_bytes_raw(),
    )
    vault = tmp_path / "vault"
    filename = vault / ".handoff-runner.enc"
    MachineCredentialVault(filename).persist(machine, age_recipient=recipient)

    def read_protected(path):
        assert path == filename
        return path.read_bytes()

    monkeypatch.setattr(production_vault, "system_path", lambda path, **_: path)
    monkeypatch.setattr(production_vault, "read_system_file", read_protected)
    profile = SimpleNamespace(
        vault_directory=vault, age_identity=identity, sops_executable=Path(sops)
    )
    assert production_vault.read_production_handoff_principal(profile) == machine
    identity.chmod(0o644)
    with pytest.raises(ValueError, match="private to the service"):
        production_vault.read_production_handoff_principal(profile)


def test_committed_handoff_export_cli_uses_managed_files(monkeypatch, capsys):
    from custos.cli.subcommands import main
    from custos.engines.nautilus import production_handoff
    from custos.local import production_identity

    profile = SimpleNamespace(management_private_key=Path("/manager.pem"))
    checks = []
    monkeypatch.setattr(production_identity, "load_production_service_identity", lambda: profile)
    monkeypatch.setattr(production_identity, "read_system_file", lambda path: path.name.encode())
    monkeypatch.setattr(production_identity, "require_inaccessible_signer", checks.append)

    def export(identity, *, manifest_bytes, permit_bytes, trust_bytes):
        assert identity is profile and checks == [profile.management_private_key]
        assert (manifest_bytes, permit_bytes, trust_bytes) == (
            b"manifest",
            b"permit",
            b"platform-handoff-trust.json",
        )
        return b'{"committed":"signed fixture"}'

    monkeypatch.setattr(production_handoff, "export_signed_handoff_commit", export, raising=False)
    assert (
        main(
            [
                "local",
                "production-handoff-export-commit",
                "--run-manifest",
                "/manifest",
                "--permit",
                "/permit",
            ]
        )
        == 0
    )
    assert capsys.readouterr().out == '{"committed":"signed fixture"}'


def test_opening_observation_cli_exports_only_the_signed_bytes(monkeypatch, capsys):
    from custos.cli.subcommands import main
    from custos.engines.nautilus import production_handoff
    from custos.local import production_identity

    profile = SimpleNamespace(management_private_key=Path("/manager.pem"))
    checked = []
    monkeypatch.setattr(production_identity, "load_production_service_identity", lambda: profile)
    monkeypatch.setattr(production_identity, "read_system_file", lambda path: path.name.encode())
    monkeypatch.setattr(production_identity, "require_inaccessible_signer", checked.append)

    async def export(identity, *, manifest_bytes, permit_bytes, trust_bytes):
        assert identity is profile and checked == [profile.management_private_key]
        assert (manifest_bytes, permit_bytes, trust_bytes) == (
            b"manifest",
            b"permit",
            b"platform-handoff-trust.json",
        )
        return b'{"observation":"signed fixture"}'

    monkeypatch.setattr(
        production_handoff, "export_signed_opening_observation", export, raising=False
    )
    args = [
        "local",
        "production-handoff-export-opening",
        "--run-manifest",
        "/manifest",
        "--permit",
        "/permit",
    ]
    assert main(args) == 0
    assert capsys.readouterr().out == '{"observation":"signed fixture"}'


def test_fixed_native_opening_export_stdout_is_not_mixed_with_native_logs():
    import subprocess
    import sys

    native = pytest.importorskip("nautilus_trader")
    if native.__version__ != "2.0.0rc5+papertrade.7":
        pytest.skip("fixed Papertrade Native candidate is required")
    root = Path(__file__).resolve().parents[1]
    program = r"""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])

from custos.cli.subcommands import main
from custos.core.runtime_authority import PAPERTRADE_CHAIN_ID, PAPERTRADE_EXCHANGE, RuntimeAccountIdentity
from custos.engines.nautilus.production_preflight import build_readonly_papertrade_node

async def export(*args, **kwargs):
    account = RuntimeAccountIdentity(
        "papertrade", "live", PAPERTRADE_CHAIN_ID, PAPERTRADE_EXCHANGE,
        "0x" + "1" * 40,
    )
    with TemporaryDirectory() as directory:
        node = build_readonly_papertrade_node(
            account, Path(directory).resolve() / "fixture.redb",
            build_id="opening-stdout-fixture", quiet_stdout=True,
        )
        node.dispose()
    return b'{"signed_fixture":"only"}'

base = "custos.local.production_identity."
with (
    patch(base + "load_production_service_identity", return_value=SimpleNamespace(management_private_key=Path("/fixture"))),
    patch(base + "require_inaccessible_signer"),
    patch(base + "read_system_file", return_value=b"fixture"),
    patch("custos.engines.nautilus.production_handoff.export_signed_opening_observation", export),
):
    raise SystemExit(main([
        "local", "production-handoff-export-opening", "--run-manifest", "/manifest", "--permit", "/permit",
    ]))
"""
    completed = subprocess.run(
        [sys.executable, "-I", "-B", "-c", program, str(root / "src")],
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == b'{"signed_fixture":"only"}'
