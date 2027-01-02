"""No network: replay CONTROL vectors through the background account check."""

import base64
import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest

from custos.core import account_verification as checks
from custos.core.credential_availability import verify_availability_bundle
from custos.core.credential_resolver import VaultRunnerCredentialResolverV1
from custos.core.machine_credential_vault import (
    MachineCredential,
    MachineCredentialError,
    MachineCredentialHttpClient,
)
from custos.core.managed_venue_key import ManagedVenueKey
from custos.core.runner_command_runtime import RunnerCredentialResolutionUnavailable
from custos.engines.nautilus.binance_account_reader import (
    BinanceAccountReader,
    VenueClock,
)
from custos.engines.nautilus.binance_key_restrictions import (
    BinanceKeyRestrictionsError,
    KeyRestrictionsCode,
)
from custos.engines.nautilus.binance_rest import BinanceUnavailable
from custos.engines.nautilus.binance_takeover import SymbolSettings, VenueAccount
from tests.engines.nautilus.test_binance_account_reader import Venue, reader
from tests.engines.nautilus.test_binance_key_restrictions import _accepted
from tests.test_credential_availability import CAPABILITY
from tests.test_order_probe_evidence import APPROVAL, EXPECTED, NOW, PASSED, key

PROBE = checks.CompletedProbe(EXPECTED, APPROVAL, PASSED)


@pytest.fixture
def job(tmp_path, monkeypatch):
    identity = MachineCredential(
        tenant_id=EXPECTED.tenant_id,
        runner_id=UUID(EXPECTED.runner_id),
        credential_id=uuid4(),
        credential_version=1,
        credential_valid_until=NOW + timedelta(days=9),
        machine_key_id=CAPABILITY.key.key_id,
        machine_credential="rkc1.test",
        private_key_bytes=b"\x52" * 32,
    )

    def publish(path, body, *, correlation_id):
        assert path == "/api/v1/runner/account-verifications"
        assert set(body) == {"document", "signature_base64"}
        assert "private" not in json.dumps(body)
        return {"account_verification_id": body["document"]["availability_receipt_id"]}

    client = Mock(credential=identity)
    client.post.side_effect = publish
    vault = Mock()
    vault.decrypt.return_value = {
        "permission_scope": "trade_no_withdraw",
        "scope_digest": "b" * 64,
        "api_key": "private",
    }
    account = Mock(spec=BinanceAccountReader)
    account.clock.return_value.value = VenueClock(int(NOW.timestamp()) * 1000, 0, 0)
    account.account_uid.return_value.value = int(EXPECTED.binance_uid)
    account.perpetual_minimum_notional.return_value.value = Decimal("6")
    account.account.return_value.value = VenueAccount(
        (("USDT", Decimal("100")),),
        (),
        (),
        (SymbolSettings("XRPUSDT", "ISOLATED", 3),),
        False,
        False,
    )
    monkeypatch.setattr(checks, "BinanceRestClient", Mock())
    restrictions = Mock()
    restrictions.read.return_value = _accepted()
    monkeypatch.setattr(checks, "BinanceAccountReader", Mock(return_value=account))
    monkeypatch.setattr(checks, "BinanceKeyRestrictionsReader", Mock(return_value=restrictions))
    monkeypatch.setattr(checks, "venue_proxy_from_environment", lambda _: None)
    worker = checks.AccountVerifier(
        tmp_path / "private.sqlite3",
        key("control"),
        CAPABILITY,
        client,
        vault,
        UUID(EXPECTED.credential_scope_id),
        "XRPUSDT",
    )
    return worker, account, restrictions


def test_wait_for_signed_probe_then_check_and_renew_without_orders(job):
    worker, account, _ = job
    assert worker.refresh(now=NOW) == "awaiting_probe"
    worker.vault.decrypt.assert_not_called()
    worker.record_completed_probe(PROBE, now=NOW)
    assert worker.refresh(now=NOW) == "published"
    first = worker.client.post.call_args.args[1]
    verify_availability_bundle(
        approval=APPROVAL,
        receipt=PASSED,
        availability=first,
        expected=EXPECTED,
        control=key("control"),
        registered=CAPABILITY,
        now=NOW,
    )
    worker.record_completed_probe(PROBE, now=NOW)
    assert worker.refresh(now=NOW + timedelta(minutes=10)) == "current"
    worker.vault.decrypt.assert_called_once_with(EXPECTED.credential_scope_id)
    later = NOW + timedelta(hours=23)
    account.clock.return_value.value = VenueClock(int(later.timestamp()) * 1000, 0, 0)
    assert worker.refresh(now=later) == "published"
    assert worker.client.post.call_count == 2
    assert worker.client.post.call_args.args[1] != first
    with pytest.raises(ValueError):
        worker.refresh(now=NOW + timedelta(days=7))
    assert worker.client.post.call_count == 2
    assert b"private" not in worker.database.read_bytes()


def test_restart_after_lost_reply_reuses_exact_evidence_with_fresh_request_id(job):
    worker, _, _ = job
    worker.record_completed_probe(PROBE, now=NOW)
    publish = worker.client.post.side_effect
    worker.client.post.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        worker.refresh(now=NOW)
    worker.client.post.side_effect = publish
    assert replace(worker).refresh(now=NOW + timedelta(seconds=1)) == "published"
    first, second = worker.client.post.call_args_list
    assert first.args == second.args
    assert first.kwargs != second.kwargs


@pytest.mark.parametrize(
    "problem",
    ["withdrawal", "uid", "clock", "mode", "leverage", "wallet", "scope", "signature", "deadline"],
)
def test_unsafe_account_never_reaches_publication(job, problem):
    worker, account, restrictions = job
    if problem == "withdrawal":
        restrictions.read.return_value["enableWithdrawals"] = True
    if problem == "uid":
        account.account_uid.return_value.value = 1
    if problem == "clock":
        account.clock.return_value.value = VenueClock(int(NOW.timestamp()) * 1000 - 30001, 0, 0)
    current = account.account.return_value.value
    if problem == "mode":
        account.account.return_value.value = replace(current, multi_assets_margin=True)
    if problem == "leverage":
        account.account.return_value.value = replace(
            current, settings=(SymbolSettings("XRPUSDT", "ISOLATED", 4),)
        )
    if problem == "wallet":
        account.account.return_value.value = replace(current, assets=(("USDT", Decimal("0")),))
    if problem == "scope":
        worker.vault.decrypt.return_value["scope_digest"] = "a" * 64
    if problem in {"uid", "withdrawal", "mode", "leverage"}:
        worker.client.post.side_effect = acknowledge
        worker.record_completed_probe(PROBE, now=NOW)
        assert worker.refresh(now=NOW) == "awaiting_probe"
        worker.client.post.assert_called_once()
        assert worker.client.post.call_args.args[1]["reason_code"].startswith(
            "venue_credential_rejected:"
        )
        return
    with pytest.raises(ValueError):
        probe = (
            replace(PROBE, receipt=PASSED | {"signature": "broken"})
            if problem == "signature"
            else PROBE
        )
        worker.record_completed_probe(
            probe, now=NOW + timedelta(days=7) if problem == "deadline" else NOW
        )
        worker.refresh(now=NOW)
    worker.client.post.assert_not_called()


def test_market_rule_requires_the_exact_active_usdt_perpetual():
    row = {
        "symbol": "XRPUSDT",
        "contractType": "PERPETUAL",
        "status": "TRADING",
        "marginAsset": "USDT",
        "quoteAsset": "USDT",
        "filters": [{"filterType": "MIN_NOTIONAL", "notional": "6.0"}],
    }
    venue = Venue(exchangeInfo={"symbols": [row]})
    assert reader(venue).perpetual_minimum_notional("XRPUSDT").value == Decimal("6")
    assert venue.unsigned == ["/fapi/v1/exchangeInfo"]
    for change in [
        {"contractType": "CURRENT_QUARTER"},
        {"quoteAsset": "BTC"},
        {"symbol": "OTHER"},
        {"status": "BREAK"},
        {"marginAsset": "BTC"},
        {"filters": []},
        {"filters": [{"filterType": "MIN_NOTIONAL", "notional": "NaN"}]},
    ]:
        with pytest.raises(BinanceUnavailable):
            reader(Venue(exchangeInfo={"symbols": [row | change]})).perpetual_minimum_notional(
                "XRPUSDT"
            )


def test_machine_refusal_is_checked_before_any_venue_access(job):
    worker, _, _ = job
    worker.record_completed_probe(PROBE, now=NOW)
    worker.client.verify_active.side_effect = MachineCredentialError("paper account")
    with pytest.raises(MachineCredentialError):
        worker.refresh(now=NOW)
    worker.client.verify_active.assert_called_once_with(require_live=True)
    worker.vault.decrypt.assert_not_called()
    worker.client.post.assert_not_called()


@pytest.mark.parametrize(
    "paper,scope",
    [(True, 1), (None, 1), (0, 1), (False, 0), (False, True), (False, None), (False, 64)],
)
def test_only_a_positive_non_paper_authority_is_eligible(job, monkeypatch, paper, scope):
    worker, _, _ = job
    identity = worker.client.credential
    client = MachineCredentialHttpClient("https://control.example.test", identity)
    response = {
        "tenant_id": identity.tenant_id,
        "runner_id": str(identity.runner_id),
        "credential_id": str(identity.credential_id),
        "credential_version": identity.credential_version,
        "machine_key_id": identity.machine_key_id,
        "state": "active",
        "credential_valid_until": identity.credential_valid_until.isoformat(),
        "scope": scope,
        "paper_only": paper,
    }
    monkeypatch.setattr(client, "post", Mock(return_value=response))
    with pytest.raises(MachineCredentialError, match="not enabled"):
        client.verify_active(require_live=True)


def test_configured_worker_uses_the_pinned_key_and_the_registered_machine(
    job, monkeypatch, tmp_path
):
    worker, _, _ = job
    tmp_path.chmod(0o700)
    monkeypatch.setenv("CUSTOS_PROBE_CONTROL_KEY_ID", worker.control.key_id)
    monkeypatch.setenv(
        "CUSTOS_PROBE_CONTROL_PUBLIC_KEY", base64.b64encode(worker.control.public_key).decode()
    )
    monkeypatch.setenv("CUSTOS_ACCOUNT_ENGINE_BINDING_ID", CAPABILITY.engine_binding_id)
    monkeypatch.setenv("CUSTOS_ACCOUNT_SCOPE_ID", str(worker.scope_id))
    monkeypatch.setenv("CUSTOS_ACCOUNT_SYMBOL", worker.symbol)
    identity = worker.client.credential
    capability = Mock(
        tenant_id=identity.tenant_id,
        runner_id=identity.runner_id,
        key_id=identity.machine_key_id,
        capability_version_id=CAPABILITY.version_id,
        capability_version=CAPABILITY.version,
        manifest_digest=CAPABILITY.manifest_digest,
        binding_status="validated",
        valid_from=checks.render_utc(NOW),
    )

    def load():
        return checks.configured_verifier(
            directory=tmp_path, client=worker.client, vault=worker.vault, capability=capability
        )

    worker.vault.decrypt.return_value["api_secret"] = "test-secret"
    assert load().probe_candidate(NOW) == (EXPECTED.binance_uid, EXPECTED.credential_scope_digest)
    load().record_completed_probe(PROBE, now=NOW)
    assert load().refresh(now=NOW) == "published"
    capability.capability_version_id = str(uuid4())
    capability.capability_version = 2
    capability.manifest_digest = "e" * 64
    capability.valid_from = checks.render_utc(NOW + timedelta(seconds=5))
    with pytest.raises(ValueError):
        load().refresh(now=NOW + timedelta(seconds=4, microseconds=999999))
    assert worker.client.post.call_count == 1
    assert load().refresh(now=NOW + timedelta(seconds=5)) == "published"
    assert (
        worker.client.post.call_args.args[1]["document"]["capability_version_id"]
        == capability.capability_version_id
    )
    tmp_path.chmod(0o755)
    with pytest.raises(ValueError):
        load()
    tmp_path.chmod(0o700)
    capability.binding_status = "pending"
    with pytest.raises(ValueError):
        load()


def test_a_valid_probe_cannot_qualify_another_contract_after_a_restart(job):
    worker, _, _ = job
    changed = replace(worker, symbol="ETHUSDT")
    with pytest.raises(ValueError):
        changed.record_completed_probe(PROBE, now=NOW)
    worker.record_completed_probe(PROBE, now=NOW)
    with pytest.raises(ValueError):
        changed.refresh(now=NOW)
    worker.vault.decrypt.assert_not_called()
    worker.client.post.assert_not_called()


@pytest.mark.parametrize("when", ["before_refresh", "during_account_read"])
def test_new_disputed_probe_prevents_old_approval_renewal(job, when):
    import sqlite3
    from contextlib import closing

    from custos.core.order_probe_execution import Execution

    worker, account, _ = job
    worker.record_completed_probe(PROBE, now=NOW)
    assert worker.refresh(now=NOW) == "published"
    task = Execution(EXPECTED, worker, lambda: NOW)
    with task._write():
        pass

    def new_attempt():
        with closing(sqlite3.connect(worker.database)) as db, db:
            db.execute(
                """INSERT INTO order_probe_execution(
                approval_id,execution_id,venue_uid,binding,approval,started,reviewed)
                VALUES(?,?,?,?,?,?,?)""",
                (
                    str(uuid4()),
                    str(uuid4()),
                    EXPECTED.binance_uid,
                    b"{}",
                    b"{}",
                    b"{}",
                    b'{"conclusion":"failed_reviewed"}',
                ),
            )

    later = NOW + timedelta(hours=23)
    account.clock.return_value.value = VenueClock(int(later.timestamp()) * 1000, 0, 0)
    if when == "before_refresh":
        new_attempt()
        assert worker.refresh(now=NOW + timedelta(minutes=10)) == "awaiting_probe"
    else:

        def on_read(*args):
            new_attempt()
            return account.account.return_value

        account.account.side_effect = on_read
    assert worker.refresh(now=later) == "awaiting_probe"
    assert worker.client.post.call_count == 1


def acknowledge(path, body, *, correlation_id):
    assert path == "/api/v1/runner/credential-scope-violations"
    assert "private" not in json.dumps(body)
    assert body["credential_scope_id"] == EXPECTED.credential_scope_id
    assert body["credential_scope_digest"] == EXPECTED.credential_scope_digest
    assert body["detail"] is None and body["availability_receipt_ids"] == []
    return {
        "schema_version": 1,
        "violation_id": str(uuid4()),
        "seal_id": str(uuid4()),
        "credential_scope_id": EXPECTED.credential_scope_id,
        "scope_sealed": True,
        "revoked_availability_receipt_ids": [],
        "replayed": False,
        "recorded_at": body["observed_at"],
    }


def test_pending_verification_from_before_key_activation_is_replaced_after_restart(job):
    worker, _, restrictions = job
    worker.record_completed_probe(PROBE, now=NOW)
    at = NOW + timedelta(seconds=5)
    publish = worker.client.post.side_effect
    seen = []

    def platform(path, body, *, correlation_id):
        seen.append(body)
        if checks._time(body["document"]["issued_at"]) < at:
            raise MachineCredentialError("key was not valid at issuance")
        return publish(path, body, correlation_id=correlation_id)

    worker.client.post.side_effect = platform
    # An earlier binary saved a document before the platform's key start time.
    with pytest.raises(MachineCredentialError):
        worker.refresh(now=NOW)
    updated = replace(worker, key_valid_from=checks.render_utc(at))
    assert updated.refresh(now=at) == "published"
    assert restrictions.read.call_count == 2
    assert (
        seen[0]["document"]["availability_receipt_id"]
        != seen[1]["document"]["availability_receipt_id"]
    )
    assert checks._time(seen[1]["document"]["issued_at"]) == at
    assert replace(updated).refresh(now=at) == "current"
    assert len(seen) == 2


def test_clock_lag_does_not_delay_a_confirmed_venue_violation(job):
    worker, _, restrictions = job
    worker.record_completed_probe(PROBE, now=NOW)
    worker = replace(worker, key_valid_from=checks.render_utc(NOW + timedelta(seconds=5)))
    worker.client.post.side_effect = acknowledge
    restrictions.read.return_value["enableWithdrawals"] = True
    assert worker.refresh(now=NOW) == "awaiting_probe"
    assert worker.client.post.call_count == 1
    assert worker.client.post.call_args.args[1]["reason_code"].endswith("withdrawals_enabled")


def next_capability(worker):
    return replace(
        worker,
        registered=replace(
            worker.registered,
            version=2,
            version_id=str(uuid4()),
            manifest_digest="e" * 64,
        ),
    )


@pytest.mark.parametrize("prior_delivered", [False, True])
def test_capability_upgrade_rechecks_the_account_before_any_new_publication(job, prior_delivered):
    worker, account, restrictions = job
    worker.record_completed_probe(PROBE, now=NOW)
    publish = worker.client.post.side_effect
    if prior_delivered:
        assert worker.refresh(now=NOW) == "published"
    else:
        worker.client.post.side_effect = TimeoutError()
        with pytest.raises(TimeoutError):
            worker.refresh(now=NOW)
    old = worker.client.post.call_args.args[1]
    updated = next_capability(worker)
    worker.client.post.side_effect = publish
    later = NOW + timedelta(minutes=4)
    account.clock.return_value.value = VenueClock(int(later.timestamp()) * 1000, 0, 0)
    assert updated.refresh(now=later) == "published"
    fresh = worker.client.post.call_args.args[1]
    assert worker.client.post.call_count == 2
    assert worker.client.verify_active.call_count == restrictions.read.call_count == 2
    assert (
        old["document"]["availability_receipt_id"] != fresh["document"]["availability_receipt_id"]
    )
    verify_availability_bundle(
        approval=APPROVAL,
        receipt=PASSED,
        availability=fresh,
        expected=EXPECTED,
        control=key("control"),
        registered=updated.registered,
        now=later,
    )
    assert replace(updated).refresh(now=later + timedelta(minutes=1)) == "current"
    assert worker.client.post.call_count == 2
    with pytest.raises(ValueError):
        worker.refresh(now=later + timedelta(minutes=1))
    assert restrictions.read.call_count == 2


@pytest.mark.parametrize("limit", ["probe", "machine"])
def test_capability_upgrade_cannot_extend_the_original_deadline(job, limit):
    worker, account, restrictions = job
    worker.record_completed_probe(PROBE, now=NOW)
    deadline = worker._verify(PROBE, NOW) + timedelta(days=7)
    if limit == "machine":
        deadline -= timedelta(days=2)
        worker.client.credential = replace(
            worker.client.credential, credential_valid_until=deadline
        )

    first = deadline - timedelta(minutes=10)
    account.clock.return_value.value = VenueClock(int(first.timestamp()) * 1000, 0, 0)
    assert worker.refresh(now=first) == "published"
    updated = next_capability(worker)
    assert updated.refresh(now=first + timedelta(seconds=1)) == "published"
    latest = worker.client.post.call_args.args[1]["document"]
    assert checks._time(latest["expires_at"]) == deadline
    with pytest.raises((ValueError, MachineCredentialError)):
        updated.refresh(now=deadline)
    assert worker.client.post.call_count == restrictions.read.call_count == 2


def test_capability_upgrade_still_reports_a_venue_permission_violation(job):
    worker, _, restrictions = job
    worker.record_completed_probe(PROBE, now=NOW)
    assert worker.refresh(now=NOW) == "published"
    worker.client.post.side_effect = acknowledge
    restrictions.read.return_value["enableWithdrawals"] = True
    assert next_capability(worker).refresh(now=NOW + timedelta(seconds=4)) == "awaiting_probe"
    assert worker.client.post.call_count == 2
    assert worker.client.post.call_args.args[1]["reason_code"].endswith("withdrawals_enabled")


def test_capability_upgrade_rechecks_after_a_transient_read_and_retries_only_the_new_identity(job):
    worker, _, restrictions = job
    worker.record_completed_probe(PROBE, now=NOW)
    assert worker.refresh(now=NOW) == "published"
    publish = worker.client.post.side_effect
    updated = next_capability(worker)
    restrictions.read.side_effect = BinanceKeyRestrictionsError(
        KeyRestrictionsCode.RATE_LIMITED, violation=False
    )
    with pytest.raises(BinanceKeyRestrictionsError):
        updated.refresh(now=NOW + timedelta(seconds=1))
    assert worker.client.post.call_count == 1
    restrictions.read.side_effect = None
    worker.client.post.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        updated.refresh(now=NOW + timedelta(seconds=2))
    worker.client.post.side_effect = publish
    assert replace(updated).refresh(now=NOW + timedelta(seconds=3)) == "published"
    old, lost, retry = worker.client.post.call_args_list
    assert old.args != lost.args == retry.args and lost.kwargs != retry.kwargs
    assert retry.args[1]["document"]["capability_version"] == 2


@pytest.mark.parametrize("problem", ["same_version", "same_id", "other_engine", "bad_signature"])
def test_capability_upgrade_never_reuses_ambiguous_evidence(job, problem):
    from contextlib import closing

    worker, _, restrictions = job
    worker.record_completed_probe(PROBE, now=NOW)
    assert worker.refresh(now=NOW) == "published"
    updated = next_capability(worker)
    if problem == "bad_signature":
        data = worker.client.post.call_args.args[1] | {"signature_base64": "broken"}
        with closing(checks._db(worker.database)) as db, db:
            db.execute("UPDATE current_probe SET verification=?", (json.dumps(data),))
    else:
        change = {
            "same_id": {"version_id": worker.registered.version_id},
            "other_engine": {"engine_binding_id": str(uuid4())},
            "same_version": {"version": worker.registered.version},
        }
        updated = replace(updated, registered=replace(updated.registered, **change[problem]))
    with pytest.raises(ValueError):
        updated.refresh(now=NOW + timedelta(seconds=4))
    assert restrictions.read.call_count == worker.client.post.call_count == 1


def test_active_verification_uses_hourly_read_and_replays_one_violation_after_restart(job):
    worker, account, restrictions = job
    worker.record_completed_probe(PROBE, now=NOW)
    assert worker.refresh(now=NOW) == "published"
    later = NOW + timedelta(hours=1)
    account.clock.return_value.value = VenueClock(int(later.timestamp()) * 1000, 0, 0)
    restrictions.read.return_value["enableWithdrawals"] = True
    worker.client.post.side_effect = TimeoutError("private")
    with pytest.raises(TimeoutError):
        worker.refresh(now=later)
    worker.client.post.side_effect = acknowledge
    restrictions.read.return_value = _accepted()
    assert replace(worker).refresh(now=later + timedelta(seconds=10)) == "awaiting_probe"
    first, retry = worker.client.post.call_args_list[-2:]
    assert first.args == retry.args and first.kwargs != retry.kwargs
    assert (
        retry.args[1]["reason_code"] == "venue_credential_rejected:binance_key_withdrawals_enabled"
    )
    assert worker.refresh(now=later + timedelta(hours=24)) == "awaiting_probe"
    assert worker.client.post.call_count == 3
    assert worker.vault.decrypt.call_count == 2
    assert b"private" not in worker.database.read_bytes()


@pytest.mark.asyncio
async def test_verification_monitor_distinguishes_outages_from_expired_probes(job, monkeypatch):
    import asyncio

    from structlog.testing import capture_logs

    worker, _, restrictions = job
    worker.record_completed_probe(PROBE, now=NOW)
    stop = asyncio.Event()
    states = []
    now = [NOW]
    monkeypatch.setattr(checks, "datetime", SimpleNamespace(now=lambda _: now[0]))
    restrictions.read.side_effect = [TimeoutError("private"), TimeoutError("private"), _accepted()]

    async def tick(wait, timeout):
        wait.close()
        assert timeout == 60
        states.append(worker.health.report())
        if len(states) == 3:
            now[0] += timedelta(days=7)
        if len(states) == 4:
            stop.set()

    monkeypatch.setattr(asyncio, "wait_for", tick)
    with capture_logs() as logs:
        await worker.run(stop)
    assert states == ["retrying", "unavailable", "current", "probe_expired"]
    assert restrictions.read.call_count == 3 and worker.client.post.call_count == 1
    assert [row["event"] for row in logs].count("account_verification_unavailable") == 2
    assert "private" not in str(logs)


def test_pending_violation_precedes_expired_probe_and_wrong_ack_cannot_clear_it(job):
    worker, _, restrictions = job
    worker.record_completed_probe(PROBE, now=NOW)
    restrictions.read.side_effect = BinanceKeyRestrictionsError(
        KeyRestrictionsCode.KEY_REJECTED, violation=True
    )
    worker.client.post.side_effect = lambda *args, **kwargs: (
        acknowledge(*args, **kwargs) | {"credential_scope_id": str(uuid4())}
    )
    with pytest.raises(ValueError, match="unconfirmed"):
        worker.refresh(now=NOW)
    worker.client.post.side_effect = acknowledge
    with pytest.raises(ValueError):
        replace(worker).refresh(now=NOW + timedelta(days=8))
    assert worker.client.post.call_count == 2
    assert worker.client.post.call_args_list[0].args == worker.client.post.call_args_list[1].args
    assert worker.vault.decrypt.call_count == 1


def test_failed_read_does_not_revoke_or_publish_and_retries_on_next_tick(job):
    worker, _, restrictions = job
    worker.record_completed_probe(PROBE, now=NOW)
    restrictions.read.side_effect = BinanceKeyRestrictionsError(
        KeyRestrictionsCode.RATE_LIMITED, violation=False
    )
    with pytest.raises(BinanceKeyRestrictionsError):
        worker.refresh(now=NOW)
    worker.client.post.assert_not_called()
    restrictions.read.side_effect = None
    assert worker.refresh(now=NOW) == "published"


def bound_verifier(worker):
    return replace(
        worker,
        vault=ManagedVenueKey(
            worker.vault,
            worker.database,
            EXPECTED.tenant_id,
            EXPECTED.runner_id,
            str(worker.scope_id),
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["api_key", "api_secret"])
async def test_live_resolver_does_not_accept_another_key_under_the_same_scope(job, field):
    worker, account, restrictions = job
    vault = worker.vault
    original = vault.decrypt.return_value | {"api_secret": "sensitive-secret"}
    vault.decrypt.return_value = original
    worker = bound_verifier(worker)
    ordinary = Mock()
    ordinary.decrypt.return_value = original
    resolver = VaultRunnerCredentialResolverV1(ordinary, managed_live=worker.vault)
    scope = SimpleNamespace(scope_id=worker.scope_id, scope_digest=EXPECTED.credential_scope_digest)
    verified = SimpleNamespace(command=SimpleNamespace(trading_mode="live"))
    with pytest.raises(RunnerCredentialResolutionUnavailable):
        await resolver.resolve(verified, scope)
    restrictions.read.return_value["enableWithdrawals"] = True
    with pytest.raises(ValueError):
        worker.probe_candidate(NOW)
    restrictions.read.return_value = _accepted()
    changed = original | {field: "another-test-key"}
    vault.decrypt.return_value = changed
    assert worker.probe_candidate(NOW)[0] == EXPECTED.binance_uid
    vault.decrypt.return_value = dict(changed)
    assert await resolver.resolve(verified, scope) == changed
    worker.record_completed_probe(PROBE, now=NOW)
    assert worker.refresh(now=NOW) == "published"
    vault.decrypt.return_value = original
    with pytest.raises(RunnerCredentialResolutionUnavailable):
        await resolver.resolve(verified, scope)
    ordinary.decrypt.assert_not_called()
    verified.command.trading_mode = "testnet"
    assert await resolver.resolve(verified, scope) == original
    restarted = replace(worker, vault=replace(worker.vault))
    with pytest.raises(ValueError, match="binance_key_changed"):
        restarted.probe_candidate(NOW)
    read_count = account.clock.call_count
    worker.client.post.side_effect = acknowledge
    assert restarted.refresh(now=NOW + timedelta(hours=1)) == "awaiting_probe"
    assert account.clock.call_count == read_count
    report = worker.client.post.call_args.args[1]
    assert report["reason_code"] == "venue_credential_rejected:binance_key_changed"
    for private in ("sensitive-secret", "another-test-key", "private"):
        assert private.encode() not in worker.database.read_bytes()
        assert private not in json.dumps(report)


def test_missing_binding_with_prior_activity_does_not_trust_a_replacement(job):
    worker, _, _ = job
    worker.record_completed_probe(PROBE, now=NOW)
    worker.vault.decrypt.return_value["api_secret"] = "replacement"
    with pytest.raises(ValueError, match="not bound"):
        bound_verifier(worker).probe_candidate(NOW)
    worker.client.post.assert_not_called()


def test_managed_account_requires_the_deployment_signer(job):
    verifier, _, _ = job
    control = verifier.control
    verifier.require_control_key(control.key_id, control.public_key)
    with pytest.raises(ValueError, match="account verification unavailable"):
        verifier.require_control_key(control.key_id, bytes(32))
    with pytest.raises(ValueError, match="account verification unavailable"):
        verifier.require_control_key("other", control.public_key)
