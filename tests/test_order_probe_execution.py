"""Crash and identity boundaries against the public CONTROL fixtures and an in-memory venue."""

import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest

from custos.core.order_probe_execution import Execution, OrderRead, ProbeRefused, Proposal
from tests.engines.nautilus.test_binance_key_restrictions import _accepted
from tests.test_managed_account import job as job
from tests.test_order_probe_evidence import APPROVAL, EXPECTED, PASSED, signed_receipt
from tests.test_order_probe_rehearsal import VENUE

WIRE = json.loads((Path(__file__).parent / "fixtures/order_probe_execution_v1.json").read_text())
START = WIRE["started"]["request"]
AT = datetime.fromisoformat(START["started_at"])
STOP = datetime.fromisoformat(WIRE["stopped"]["request"]["stopped_at"])
CLOSE = datetime.fromisoformat(WIRE["closed"]["case"]["receipt"]["received_at"])


class Local:
    def __init__(self):
        self.now = AT
        self.starts = []
        self.stops = []
        self.sends = []
        self.cancels = []
        self.closes = []
        self.offer = Proposal(VENUE, _accepted(), "1.9", "6", True, True)
        self.current = OrderRead(
            START["client_order_id"],
            "8389765590123456789",
            VENUE.instrument,
            EXPECTED.binance_uid,
            "open",
            "0",
            0,
            "0",
            "buy",
            "1.9",
            "6",
            "limit",
            "GTX",
        )
        self.last = replace(self.current, status="canceled")
        self.reply = deepcopy(WIRE["started"]["response"])
        self.case = deepcopy(WIRE["closed"])
        self.lost = None

    def started(self, body):
        self.starts.append(body)
        assert json.loads(body) == START
        self.now = max(self.now, AT + timedelta(milliseconds=250))
        if self.lost == "start":
            raise TimeoutError
        return self.reply

    def observe(self, instrument, since, client_order_id):
        assert instrument == VENUE.instrument
        assert since == AT.replace(minute=0, microsecond=0)
        assert client_order_id == START["client_order_id"]
        return self.offer

    def submit_post_only(self, order):
        self.sends.append(order)
        if self.lost == "order":
            raise TimeoutError

    def lookup(self, instrument, client_order_id):
        assert instrument == VENUE.instrument and client_order_id == START["client_order_id"]
        if self.lost == "read":
            raise TimeoutError
        return self.last if self.cancels else self.current

    def cancel(self, instrument, client_order_id):
        self.now = max(self.now, STOP)
        self.cancels.append((instrument, client_order_id))
        if self.lost == "cancel":
            raise TimeoutError

    def stopped(self, body):
        self.stops.append(body)
        if self.lost == "stop":
            raise TimeoutError
        if body in self.stops[:-1]:
            return WIRE["stopped"]["response"] | {"effect": "replayed"}
        return WIRE["stopped"]["response"]

    def close(self, body):
        self.closes.append(body)
        if self.lost == "close":
            raise TimeoutError
        return self.case


@pytest.fixture
def context(job):
    env = Local()
    job[1].clock.return_value.value = replace(
        job[1].clock.return_value.value, server_ms=int(CLOSE.timestamp()) * 1000
    )
    return Execution(EXPECTED, job[0], lambda: env.now), env


def complete(execution, env):
    assert execution.dispatch_once(APPROVAL, env, env)
    env.now = AT + timedelta(seconds=58)
    assert json.loads(execution.reconcile(env)) == WIRE["stopped"]["request"]
    env.now = CLOSE


def test_closed_probe_automatically_reaches_account_checks_once(context):
    execution, env = context
    complete(execution, env)
    assert execution.authority.refresh(now=CLOSE) == "awaiting_probe"
    assert execution.deliver(env) == "awaiting_signature"
    assert execution.deliver(env, PASSED) == "handed_off"
    assert replace(execution).deliver(env) == "handed_off"
    assert len(env.closes) == 1
    assert json.loads(env.closes[0]) == {"signed_receipt": PASSED}
    assert len(env.cancels) == len(env.sends) == 1
    execution.authority.vault.decrypt.assert_not_called()
    assert execution.authority.refresh(now=CLOSE) == "published"
    assert execution.authority.refresh(now=CLOSE) == "current"
    assert execution.authority.client.post.call_count == 1


def test_lost_start_response_reuses_exact_start_then_attempts_only_once(context):
    execution, env = context
    env.lost = "start"
    with pytest.raises(TimeoutError):
        execution.dispatch_once(APPROVAL, env, env)
    assert not env.sends
    env.lost = None
    env.reply["replayed"] = True
    assert replace(execution).dispatch_once(APPROVAL, env, env)
    assert env.starts[0] == env.starts[1]
    assert not replace(execution).dispatch_once(APPROVAL, env, env)
    assert len(env.sends) == 1


def test_a_replayed_start_without_local_history_is_never_a_new_attempt(context):
    execution, env = context
    env.reply["replayed"] = True
    assert not execution.dispatch_once(APPROVAL, env, env)
    assert not replace(execution).dispatch_once(APPROVAL, env, env)
    assert not env.sends


def test_a_timeout_after_dispatch_reconciles_by_id_without_resubmitting(context):
    execution, env = context
    env.lost = "order"
    with pytest.raises(TimeoutError):
        execution.dispatch_once(APPROVAL, env, env)
    assert not replace(execution).dispatch_once(APPROVAL, env, env)
    assert len(env.sends) == 1
    env.lost = "cancel"
    env.now = AT + timedelta(seconds=58)
    assert json.loads(execution.reconcile(env))["result"] == "passed"
    assert env.cancels == [(VENUE.instrument, env.sends[0].client_order_id)]


def test_two_callers_cannot_dispatch_twice(context):
    execution, env = context
    barrier = Barrier(2)

    def run(_):
        barrier.wait(timeout=4)
        return replace(execution).dispatch_once(APPROVAL, env, env)

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(run, range(2)))
    assert sorted(outcomes) == [False, True]
    assert len(env.sends) == 1


@pytest.mark.parametrize(
    "problem",
    ["closed", "runner", "scope", "credit", "approved_by", "id", "unknown", "start", "account"],
)
def test_a_different_or_unfinished_control_case_cannot_activate_an_account(context, problem):
    execution, env = context
    complete(execution, env)
    record = env.case["case"]
    if problem == "closed":
        record["status"] = "running"
    if problem == "runner":
        record["runner_id"] = str(uuid4())
    if problem == "scope":
        record["credential_scope_id"] = str(uuid4())
    if problem == "credit":
        env.case["disposition"] = "pending_review"
    if problem == "approved_by":
        record["decision"]["decided_by"] = record["requested_by"]
    if problem == "id":
        record["receipt"]["receipt_id"] = str(uuid4())
    if problem == "unknown":
        record["result_unknown"] = True
    if problem == "start":
        record["execution"]["start_confirmed_at"] = START["started_at"]
    if problem == "account":
        record["venue_account_key"]["value"] = "binance:987"
    with pytest.raises(ProbeRefused):
        execution.deliver(env, PASSED)
    assert execution.authority.refresh(now=env.now) == "awaiting_probe"
    assert not execution.dispatch_once(APPROVAL, env, env)


@pytest.mark.parametrize(
    "problem", ["lookup", "identity", "trade", "delta", "fill", "wrong_id", "still_open", "expired"]
)
def test_ambiguous_or_filled_orders_require_review_even_with_a_signed_success(context, problem):
    execution, env = context
    assert execution.dispatch_once(APPROVAL, env, env)
    if problem == "lookup":
        env.lost = "read"
    if problem == "identity":
        env.current = replace(env.current, binance_uid="987")
    if problem == "trade":
        env.last = replace(env.last, trade_count=1)
    if problem == "delta":
        env.last = replace(env.last, position_delta="1")
    if problem == "fill":
        env.last = replace(env.last, filled_quantity="0.1")
    if problem == "wrong_id":
        env.last = replace(env.last, venue_order_id="another")
    if problem == "still_open":
        env.last = replace(env.last, status="open")
    if problem == "expired":
        env.current = replace(env.current, status="expired")
    env.now = STOP
    stopped = execution.reconcile(env)
    assert json.loads(stopped)["result"] != "passed"
    env.now = CLOSE
    assert execution.deliver(env, PASSED) == "review_required"
    assert not env.closes
    assert execution.authority.refresh(now=CLOSE) == "awaiting_probe"
    assert not replace(execution).dispatch_once(APPROVAL, env, env)


@pytest.mark.parametrize(
    "problem",
    [
        "confirmation",
        "wrong_approval",
        "deadline",
        "prior",
        "exposure",
        "permissions",
        "expired",
        "uid",
    ],
)
def test_refusals_never_cross_the_order_boundary(context, problem):
    execution, env = context
    if problem == "confirmation":
        env.reply["confirmation"]["execution_id"] = str(uuid4())
    if problem == "wrong_approval":
        env.reply["confirmation"]["approval_id"] = str(uuid4())
    if problem == "deadline":
        env.reply["confirmation"]["local_deadline_at"] = START["started_at"]
    if problem == "prior":
        env.offer = replace(env.offer, history_clear=False)
    if problem == "exposure":
        env.offer = replace(env.offer, account_flat=False)
    if problem == "permissions":
        env.offer = replace(env.offer, restrictions={})
    if problem == "expired":
        env.now = AT + timedelta(hours=2)
    if problem == "uid":
        env.offer = replace(env.offer, venue=replace(VENUE, binance_uid="123"))
    with pytest.raises(ProbeRefused):
        execution.dispatch_once(APPROVAL, env, env)
    assert not env.sends


def test_a_valid_signature_cannot_change_the_order_that_was_attempted(context):
    execution, env = context
    complete(execution, env)
    other = signed_receipt(lambda r: r["order"].update(venue_order_id="123"))
    with pytest.raises(ProbeRefused):
        execution.deliver(env, other)
    assert not env.closes
    assert execution.authority.refresh(now=CLOSE) == "awaiting_probe"


def test_lost_stop_and_close_answers_replay_the_persisted_bytes(context):
    execution, env = context
    complete(execution, env)
    env.lost = "stop"
    with pytest.raises(TimeoutError):
        execution.deliver(env, PASSED)
    env.lost = "close"
    with pytest.raises(TimeoutError):
        replace(execution).deliver(env, PASSED)
    assert execution.authority.refresh(now=CLOSE) == "awaiting_probe"
    env.lost = None
    assert replace(execution).deliver(env) == "handed_off"
    assert len(set(env.closes)) == len(set(env.stops)) == 1
    assert not execution.dispatch_once(APPROVAL, env, env)
    assert len(env.sends) == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("price", "1.8"),
        ("quantity", "5"),
        ("side", "sell"),
        ("time_in_force", "GTC"),
        ("order_type", "market"),
        ("instrument", "ETHUSDT-PERP.BINANCE"),
    ],
)
def test_different_order_terms_never_qualify(context, field, value):
    execution, env = context
    assert execution.dispatch_once(APPROVAL, env, env)
    env.last = replace(env.last, **{field: value})
    assert json.loads(execution.reconcile(env))["result"] == "terminal_unknown"
    assert not replace(execution).dispatch_once(APPROVAL, env, env)


def test_another_execution_cannot_use_the_same_approval(context):
    execution, env = context
    assert execution.dispatch_once(APPROVAL, env, env)
    other = replace(execution, expected=replace(EXPECTED, execution_id=str(uuid4())))
    with pytest.raises(ProbeRefused):
        other.dispatch_once(APPROVAL, env, env)
    assert len(env.starts) == len(env.sends) == 1


def test_local_refusal_is_durable_even_if_the_account_later_looks_flat(context):
    execution, env = context
    env.offer = replace(env.offer, account_flat=False)
    with pytest.raises(ProbeRefused):
        execution.dispatch_once(APPROVAL, env, env)
    env.offer = replace(env.offer, account_flat=True)
    assert not replace(execution).dispatch_once(APPROVAL, env, env)
    assert json.loads(execution.reconcile(env))["result"] == "local_rejected"
    assert not env.sends


def test_an_unresolved_cancel_is_retried_but_its_failure_stays_visible(context):
    execution, env = context
    assert execution.dispatch_once(APPROVAL, env, env)
    env.last = env.current
    notice = execution.reconcile(env)
    assert json.loads(notice)["result"] == "cancel_failed"
    assert replace(execution).reconcile(env) == notice
    assert len(env.cancels) == 2
    assert len(env.sends) == 1
    env.last = replace(env.current, status="canceled")
    assert execution.reconcile(env) == notice
    assert execution.authority.refresh(now=env.now) == "awaiting_probe"


def test_a_late_cancel_is_still_attempted_and_requires_review(context):
    execution, env = context
    assert execution.dispatch_once(APPROVAL, env, env)
    env.now += timedelta(seconds=61)
    assert json.loads(execution.reconcile(env))["result"] == "terminal_unknown"
    assert len(env.cancels) == 1


def test_delayed_confirmation_cannot_be_retried_as_a_new_order(context):
    execution, env = context
    started = env.started

    def late(body):
        answer = started(body)
        env.now = datetime.fromisoformat(answer["confirmation"]["local_deadline_at"]) + timedelta(
            seconds=1
        )
        return answer

    env.started = late
    with pytest.raises(ProbeRefused):
        execution.dispatch_once(APPROVAL, env, env)
    env.now = AT
    assert not replace(execution).dispatch_once(APPROVAL, env, env)
    assert not env.sends


def test_a_stopped_answer_for_another_operation_never_closes_the_case(context):
    execution, env = context
    complete(execution, env)
    env.stopped = lambda _body: WIRE["stopped"]["response"] | {"execution_id": str(uuid4())}
    with pytest.raises(ProbeRefused):
        execution.deliver(env, PASSED)
    assert not env.closes
    assert execution.authority.refresh(now=env.now) == "awaiting_probe"


@pytest.mark.parametrize(
    "overrides",
    [
        {"effect": "different_execution_id_moved_to_review"},
        {"effect": "unconfirmed_local_reject_recorded"},
        {"effect": "replayed", "alerted": True},
        {"effect": "replayed", "execution_id": str(uuid4())},
    ],
)
def test_replayed_or_late_stop_cannot_bypass_a_hold(context, overrides):
    execution, env = context
    complete(execution, env)
    assert execution.deliver(env) == "awaiting_signature"
    env.stopped = lambda _body: WIRE["stopped"]["response"] | overrides
    with pytest.raises(ProbeRefused):
        replace(execution).deliver(env, PASSED)
    assert not env.closes
    assert execution.authority.refresh(now=env.now) == "awaiting_probe"


def test_stored_proof_survives_a_lost_stop_reply_without_requiring_resubmission(context):
    execution, env = context
    complete(execution, env)
    env.lost = "stop"
    with pytest.raises(TimeoutError):
        execution.deliver(env, PASSED)
    env.lost = None
    assert replace(execution).deliver(env) == "handed_off"
    assert json.loads(env.closes[0]) == {"signed_receipt": PASSED}
    assert len(set(env.stops)) == 1


def test_unfinished_account_hold_takes_precedence_over_a_new_approval(context):
    import sqlite3

    execution, env = context
    env.lost = "start"
    with pytest.raises(TimeoutError):
        execution.dispatch_once(APPROVAL, env, env)
    # A different case for this account was left behind by a previous run.
    with sqlite3.connect(execution.authority.database) as db:
        db.execute(
            "UPDATE order_probe_execution SET approval_id=?, execution_id=?",
            (str(uuid4()), str(uuid4())),
        )
    env.lost = None
    with pytest.raises(ProbeRefused, match="another probe"):
        replace(execution).dispatch_once(APPROVAL, env, env)
    assert len(env.starts) == 1
    assert not env.sends


@pytest.mark.parametrize(
    "change", ["invalid_signature", "changed_identity", "changed_contract", "writable_state"]
)
def test_start_requires_independent_binding_before_any_contact(context, change):
    execution, env = context
    approval = deepcopy(APPROVAL)
    if change == "invalid_signature":
        approval["signature"] += "A"
    elif change == "changed_identity":
        execution = replace(execution, expected=replace(EXPECTED, binance_uid="13"))
    elif change == "changed_contract":
        execution = replace(execution, authority=replace(execution.authority, symbol="ETHUSDT"))
    else:
        execution.authority.database.parent.chmod(0o770)
    with pytest.raises(ValueError):
        execution.dispatch_once(approval, env, env)
    assert not env.starts and not env.sends
    execution.authority.client.verify_active.assert_not_called()


def test_approval_cannot_be_retried_after_a_late_final_order_check(context):
    execution, env = context
    ordinary_lookup = env.lookup

    def delayed(instrument, client_order_id):
        if env.cancels:
            env.now = AT + timedelta(minutes=3)
        return ordinary_lookup(instrument, client_order_id)

    env.lookup = delayed
    assert execution.dispatch_once(APPROVAL, env, env)
    assert json.loads(execution.reconcile(env))["result"] == "terminal_unknown"
    assert not replace(execution).dispatch_once(APPROVAL, env, env)
    assert len(env.sends) == 1


def test_machine_control_signs_a_new_nonce_for_identical_durable_notifications(
    context, monkeypatch
):
    import hashlib
    from io import BytesIO
    from unittest.mock import Mock

    from custos.core.machine_credential_vault import (
        MachineCredentialHttpClient,
        MachineCredentialTransportError,
    )
    from custos.core.order_probe_control import MachineProbeControl

    execution, env = context
    identity = replace(
        execution.authority.client.credential,
        credential_valid_until=AT.replace(year=2099),
    )
    http = MachineCredentialHttpClient("https://local.invalid", identity)
    execution = replace(execution, authority=replace(execution.authority, client=http))
    control = MachineProbeControl(execution)
    seen = []

    def respond(request, *, timeout):
        path = request.selector
        body = request.data
        headers = {k.lower(): v for k, v in request.header_items()}
        assert headers["x-crucible-body-sha256"] == hashlib.sha256(body).hexdigest()
        assert headers["x-crucible-deployment-instance-id"] == "-"
        if path == "/api/v1/runner-credentials/verify":
            reply = json.loads(body) | {
                "state": "active",
                "scope": 3,
                "paper_only": False,
                "machine_key_id": identity.machine_key_id,
                "credential_valid_until": identity.credential_valid_until.isoformat(),
            }
        else:
            seen.append((headers["x-crucible-request-id"], headers["x-crucible-machine-signature"]))
            if path == "/api/v1/runner-order-probes/started":
                reply = env.started(body)
            elif path == "/api/v1/runner-order-probes/receipts":
                reply = env.close(body)
            else:
                assert path == "/api/v1/runner-order-probes/stopped"
                reply = env.stopped(body)
        return BytesIO(json.dumps(reply).encode())

    monkeypatch.setattr("urllib.request.build_opener", lambda *_: Mock(open=respond))
    env.lost = "start"
    with pytest.raises(MachineCredentialTransportError) as lost_start:
        execution.dispatch_once(APPROVAL, control, env)
    assert isinstance(lost_start.value.__cause__, TimeoutError)
    with pytest.raises(ProbeRefused):
        control.started(b"{}")
    env.lost = None
    env.reply["replayed"] = True
    assert execution.dispatch_once(APPROVAL, control, env)
    with pytest.raises(ProbeRefused):
        control.started(env.starts[0])
    env.now = AT + timedelta(seconds=58)
    execution.reconcile(env)
    env.now = CLOSE
    assert execution.deliver(control) == "awaiting_signature"
    with pytest.raises(ProbeRefused):
        control.close(b"{}")
    env.lost = "close"
    with pytest.raises(MachineCredentialTransportError) as lost_close:
        execution.deliver(control, PASSED)
    assert isinstance(lost_close.value.__cause__, TimeoutError)
    env.lost = None
    restarted = replace(execution)
    assert restarted.deliver(MachineProbeControl(restarted)) == "handed_off"
    assert len(env.sends) == len(env.cancels) == 1
    assert len(env.closes) == 2 and env.closes[0] == env.closes[1]
    assert env.starts[0] == env.starts[1] and env.stops[0] == env.stops[1]
    assert len({nonce for nonce, _ in seen}) == 7
    assert len({signature for _, signature in seen}) == 7


def test_machine_control_refusal_stops_without_contacting_the_venue(context):
    from custos.core.machine_credential_vault import MachineCredentialRejectedError
    from custos.core.order_probe_control import MachineProbeControl

    execution, env = context
    control = MachineProbeControl(execution)
    execution.authority.client.post.side_effect = MachineCredentialRejectedError("conflict")
    with pytest.raises(ProbeRefused):
        execution.dispatch_once(APPROVAL, control, env)
    assert not execution.dispatch_once(APPROVAL, control, env)
    assert not env.sends
    assert execution.authority.client.post.call_count == 1
    execution.authority.client.post.side_effect = None
    assert execution.deliver(control) == "review_required"
    route, stop = execution.authority.client.post.call_args.args
    assert route == "/api/v1/runner-order-probes/stopped"
    assert stop["local_reject_reason"] == "start_not_confirmed"
