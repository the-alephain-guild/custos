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


@pytest.mark.parametrize("extra", [[], ["--chain-check"]])
def test_handoff_cli_explicitly_selects_chain_check(monkeypatch, capsys, extra):
    import json

    from custos.cli.subcommands import main
    from custos.engines.nautilus import production_handoff
    from custos.local import production_identity

    profile = object()
    monkeypatch.setattr(production_identity, "load_production_service_identity", lambda: profile)
    monkeypatch.setattr(production_identity, "read_system_file", lambda path: b"manifest bytes")

    async def observe(protected_profile, manifest, *, chain_check):
        assert protected_profile is profile
        assert manifest == b"manifest bytes"
        assert chain_check is bool(extra)
        return {"venue_flat": True, "chain_checked": chain_check}

    monkeypatch.setattr(production_handoff, "observe_handoff_venue", observe)
    assert main(["local", "production-handoff-check", "--run-manifest", "/manifest", *extra]) == 0
    assert json.loads(capsys.readouterr().out) == {"venue_flat": True, "chain_checked": bool(extra)}
