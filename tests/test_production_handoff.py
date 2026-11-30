"""Independent venue observations must cover the retired source floor."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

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
