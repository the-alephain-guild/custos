"""A background job with real test signatures and no network or human receipt input."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from custos.core.managed_probe import FinalObservation, ManagedProbe
from custos.core.order_probe_evidence import _canonical, _verified
from custos.core.order_probe_execution import Execution, ProbeRefused
from custos.engines.nautilus.binance_account_reader import VenueClock
from tests.test_managed_account import job as job
from tests.test_order_probe_evidence import APPROVAL, EXPECTED, PASSED
from tests.test_order_probe_execution import AT, CLOSE, START, Local


@pytest.fixture
def managed(job):
    env = Local()
    authority, account, _ = job
    account.clock.return_value.value = VenueClock(int(CLOSE.timestamp()) * 1000, 0, 0)
    original = authority.client.post.side_effect
    env.has_live_instance = lambda uid: False
    env.clock_sample = lambda: VenueClock(int(AT.timestamp()) * 1000 + AT.microsecond // 1000, 0, 5)
    env.final = FinalObservation(env.last, AT + timedelta(seconds=1), 0, True)
    env.final_reads = 0

    def final(instrument, client_id):
        assert client_id == START["client_order_id"] and instrument == env.last.instrument
        env.final_reads += 1
        return env.final

    def post(path, body, *, correlation_id):
        if path == "/api/v1/runner-order-probes/started":
            return env.started(_canonical(body))
        if path == "/api/v1/runner-order-probes/stopped":
            env.now = CLOSE
            if body["result"] in ("filled", "terminal_unknown"):
                env.lost = "stop" if getattr(env, "lose_review", False) else None
                return env.stopped(_canonical(body)) | {"alerted": True}
            return env.stopped(_canonical(body))
        if path == "/api/v1/runner-order-probes/receipts":
            evidence = _verified(body["signed_receipt"], authority.registered.key, receipt=True)
            assert evidence["order"]["notional"] == "11.4"
            assert evidence["order"]["venue_order_id"] == env.current.venue_order_id
            assert evidence["execution_id"] == EXPECTED.execution_id
            env.case["receipt_id"] = evidence["receipt_id"]
            env.case["case"]["receipt"]["receipt_id"] = evidence["receipt_id"]
            return env.close(_canonical(body))
        return original(path, body, correlation_id=correlation_id)

    env.final_observation = final
    authority.client.post.side_effect = post
    return ManagedProbe(Execution(EXPECTED, authority, lambda: env.now), env), env


def test_automatic_signing_survives_lost_close_and_hands_off_without_an_upload(managed):
    task, env = managed
    env.lost = "close"
    with pytest.raises(TimeoutError):
        task.advance(APPROVAL)
    assert task.execution.authority.refresh(now=CLOSE) == "awaiting_probe"
    env.lost = None
    restarted = ManagedProbe(replace(task.execution), env)
    assert restarted.advance(APPROVAL) == "handed_off"
    assert restarted.advance(APPROVAL) == "handed_off"
    assert len(env.closes) == 2 and env.closes[0] == env.closes[1]
    assert json.loads(env.closes[0])["signed_receipt"] != PASSED
    assert env.final_reads == len(env.sends) == len(env.cancels) == 1
    task.execution.authority.vault.decrypt.assert_not_called()
    assert task.execution.authority.refresh(now=CLOSE) == "published"
    assert task.execution.authority.refresh(now=CLOSE) == "current"


def test_no_resubmit_after_ambiguous_order_and_no_new_clock_after_start(managed):
    task, env = managed
    env.lost = "order"
    with pytest.raises(TimeoutError):
        task.advance(APPROVAL)
    env.lost = None
    env.clock_sample = lambda: pytest.fail("recovery requested a different clock")
    env.has_live_instance = lambda uid: True
    assert ManagedProbe(replace(task.execution), env).advance(APPROVAL) == "handed_off"
    assert len(env.sends) == len(env.cancels) == 1


@pytest.mark.parametrize("invalid", ["clock", "uncertainty", "running", "unknown"])
def test_no_start_without_a_bounded_clock_and_absent_live_instance(managed, invalid):
    task, env = managed
    sample = env.clock_sample()
    if invalid == "clock":
        env.clock_sample = lambda: replace(sample, server_ms=sample.server_ms - 5100)
    elif invalid == "uncertainty":
        env.clock_sample = lambda: replace(sample, ahead_ms=29999)
    else:
        env.has_live_instance = lambda uid: True if invalid == "running" else None
    with pytest.raises(ProbeRefused):
        task.advance(APPROVAL)
    assert not env.sends and not env.starts


@pytest.mark.parametrize(
    "bad",
    [
        {"open_orders": 1},
        {"account_flat": False},
        {"submitted_at": AT - timedelta(seconds=1)},
        {"trade_count": 1},
        {"filled_quantity": "1"},
        {"position_delta": "0.5"},
        {"venue_order_id": "wrong"},
        {"status": "open"},
        {"binance_uid": "123"},
    ],
)
def test_conflicting_final_snapshot_holds_after_restart_even_if_later_clear(managed, bad):
    task, env = managed
    good = env.final
    if set(bad).issubset({"open_orders", "account_flat", "submitted_at"}):
        env.final = replace(good, **bad)
    else:
        env.final = replace(good, order=replace(good.order, **bad))
    assert task.advance(APPROVAL) == "review_required"
    env.final = good
    assert ManagedProbe(replace(task.execution), env).advance(APPROVAL) == "review_required"
    assert env.final_reads == len(env.sends) == len(env.cancels) == 1
    assert len(env.stops) == 2 and not env.closes
    assert json.loads(env.stops[1])["result"] in ("terminal_unknown", "filled")
    assert task.execution.authority.refresh(now=CLOSE) == "awaiting_probe"


def test_contradiction_is_persisted_before_retrying_the_review_notice(managed):
    task, env = managed
    env.final = replace(env.final, order=replace(env.final.order, filled_quantity="0.5"))
    env.lose_review = True
    with pytest.raises(TimeoutError):
        task.advance(APPROVAL)
    env.lose_review = False
    assert ManagedProbe(replace(task.execution), env).advance(APPROVAL) == "review_required"
    assert env.stops[1] == env.stops[2]
    assert json.loads(env.stops[1])["filled_quantity"] == "0.5"
    assert not env.closes


def test_live_instance_appearing_after_start_prevents_submission(managed):
    task, env = managed
    env.has_live_instance = lambda uid: bool(env.starts)
    assert task.advance(APPROVAL) == "review_required"
    assert not env.sends
    assert json.loads(env.stops[0])["local_reject_reason"] == "live_instance_running"


@pytest.mark.parametrize(
    "failure", ["live", "account", "scope", "approval", "absent", "ok", "recovery"]
)
def test_machine_preflight_and_background_pickup(managed, failure):
    from uuid import uuid4

    from custos.core.probe_worker import ProbeWorker

    task, env = managed
    env.pending = lambda _approval_id: False
    env.process = lambda job, approval: ManagedProbe(job, env).advance(approval)
    worker = ProbeWorker(task.execution.authority, env, lambda: env.now)
    client = worker.verifier.client
    base_post = client.post.side_effect
    uid = EXPECTED.binance_uid
    posts = []

    def post(path, body, *, correlation_id):
        if path.endswith("/check-in"):
            posts.append(body)
            assert set(body) == {
                "binance_uid",
                "instrument_id",
                "credential_scope_id",
                "credential_scope_digest",
                "schema_version",
            }
            assert body["binance_uid"] == uid
            item = {
                "approval_id": EXPECTED.approval_id,
                "execution_id": EXPECTED.execution_id,
                "approval_digest": EXPECTED.approval_digest,
                "signed_approval": APPROVAL,
            }
            if failure == "approval":
                item["approval_digest"] = "a" * 64
            return {
                "schema_version": 1,
                "target_id": str(uuid4()),
                "assignment": None if failure == "absent" else item,
            }
        return base_post(path, body, correlation_id=correlation_id)

    client.post.side_effect = post
    from custos.core import account_verification as checks

    account = checks.BinanceAccountReader.return_value
    account.clock.return_value.value = env.clock_sample()
    if failure == "live":
        env.has_live_instance = lambda _: True
    if failure == "account":
        account.account.return_value.value = replace(
            account.account.return_value.value, open_orders=(object(),)
        )
    if failure == "scope":
        worker.verifier.vault.decrypt.return_value["scope_digest"] = "a" * 64
    if failure in ("live", "account", "scope", "approval"):
        with pytest.raises(ValueError):
            worker.advance()
        assert not env.starts and not env.sends
        return
    if failure == "absent":
        assert worker.advance() == "awaiting_approval"
        assert not env.sends
        return
    if failure == "recovery":
        env.lost = "order"
        with pytest.raises(TimeoutError):
            worker.advance()
        env.lost = None
        account.clock.side_effect = AssertionError("recovery must precede preflight")
    assert replace(worker).advance() == "handed_off"
    assert len(env.sends) == len(env.cancels) == len(posts) == 1
