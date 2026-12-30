"""A signed review request can observe a disabled key, never disable or release it."""

import base64
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from custos.core import account_disposal, capital_recovery
from custos.core.order_probe_evidence import ProbeKey, _canonical
from custos.engines.nautilus.binance_rest import RestAnswer
from tests.engines.nautilus.test_binance_account_reader import GOOD_KEY
from tests.test_capital_recovery import scene as scene
from tests.test_managed_account import bound_verifier
from tests.test_managed_account import job as job
from tests.test_order_probe_evidence import NOW

PERMISSIONS = "/sapi/v1/account/apiRestrictions"
POSITIONS = "/fapi/v3/account"
ORDERS = "/fapi/v1/openOrders"
CONDITIONAL = "/fapi/v1/openAlgoOrders"
ACCOUNT = "/api/v3/account"
STAMP = int(NOW.timestamp()) * 1000


@pytest.fixture
def check(scene, monkeypatch):
    signer = Ed25519PrivateKey.generate()
    control = ProbeKey("host", signer.public_key().public_bytes_raw())
    account = replace(bound_verifier(scene.v), control=control)
    assert account.refresh(now=NOW) == "awaiting_probe"
    record = scene.v.vault.decrypt.return_value
    record["api_secret"] = "sensitive-secret"
    account.vault.confirm(record)
    task = {k: scene.task[k] for k in ("read_id", "target", "actor_id", "issued_at")}
    task.update(
        purpose="account_disposal",
        request_id=None,
        reviewed_evidence_digest=None,
        expires_at=int(NOW.timestamp()) + 120,
    )
    venue = SimpleNamespace(
        trading_mode="live",
        calls=[],
        responses={
            "/fapi/v1/time": {"serverTime": STAMP},
            ACCOUNT: {"uid": 123},
            PERMISSIONS: {**GOOD_KEY, "enableFutures": False},
            POSITIONS: {"assets": [{"asset": "USDT", "walletBalance": "79.12"}], "positions": []},
            ORDERS: [],
            CONDITIONAL: [],
            "/fapi/v1/accountConfig": {"multiAssetsMargin": False, "dualSidePosition": False},
        },
    )
    worker = replace(scene.worker, verifier=account)
    c = SimpleNamespace(
        worker=worker,
        stop=scene.stop,
        task=task,
        venue=venue,
        responses=[],
        domain=account_disposal.DOMAIN,
        late=False,
        tamper=False,
    )

    def get(path, params, *, signed=True, within_secs):
        assert signed == (path != "/fapi/v1/time") and 0 < within_secs <= 30
        if path in (ORDERS, CONDITIONAL):
            assert params == {}
        venue.calls.append(path)
        value = venue.responses[path]
        if callable(value):
            value = value(venue.calls.count(path))
        return RestAnswer(value, STAMP, STAMP, STAMP, 1)

    venue.get = get
    client = Mock()
    client.return_value.reads.return_value = venue
    c.transport = client
    monkeypatch.setattr(account_disposal, "BinanceRestClient", client)
    monkeypatch.setattr(account_disposal, "venue_proxy_from_environment", lambda env: None)

    def post(path, body, *, correlation_id, **deployment):
        if path == capital_recovery.POLL:
            assert body["credential_scope_id"] == str(account.scope_id)
            doc = dict(
                schema_version=1, poll_id=str(uuid4() if c.late else correlation_id), job=task
            )
            signature = signer.sign(c.domain + _canonical(doc))
            if c.tamper:
                doc["job"]["target"]["binance_uid"] = "987"
            return dict(
                body=doc, key_id=control.key_id, signature=base64.b64encode(signature).decode()
            )
        assert path == account_disposal.ANSWER
        assert set(deployment) == {
            "deployment_instance_id",
            "deployment_spec_id",
            "deployment_spec_digest",
        }
        assert all(body[k] == scene.target[k] == deployment[k] for k in deployment)
        c.responses.append(body)
        return {"schema_version": 1, "read_id": task["read_id"]}

    account.client.post.side_effect = post
    return c


def test_the_bound_account_is_read_twice_again_for_each_reviewer(check):
    c = check
    # The normal venue contract permits additional flags only if explicitly false.
    c.venue.responses[PERMISSIONS]["futurePermission"] = False
    assert c.worker.poll(c.stop)
    c.task.update(
        request_id=str(uuid4()),
        actor_id=str(uuid4()),
        read_id=str(uuid4()),
        reviewed_evidence_digest="d" * 64,
    )
    assert c.worker.poll(c.stop)
    assert len(c.responses) == 2 and c.responses[0]["read_id"] != c.responses[1]["read_id"]
    for response in c.responses:
        assert response["observation"] == {
            "account_uid": "123",
            "disabled_at_ms": STAMP,
            "observed_at_ms": STAMP,
            "checks": 2,
            "positions": 0,
            "open_orders": 0,
            "conditional_orders": 0,
        }
    for path in (ORDERS, CONDITIONAL, POSITIONS, ACCOUNT):
        assert c.venue.calls.count(path) == 4
    assert c.venue.calls.count(PERMISSIONS) == 6
    assert all(
        word not in json.dumps(c.responses) for word in ("private", "sensitive-secret", "79.12")
    )
    assert all(call[0] == "reads" for call in c.transport.return_value.method_calls)


@pytest.mark.parametrize(
    "problem",
    [
        "changed_id",
        "changed_generation",
        "wrong_machine",
        "old_poll",
        "mixed_job",
        "tamper",
        "missing_digest",
        "wrong_purpose",
        "other_signature",
        "expired",
        "too_long",
        "testnet",
    ],
)
def test_an_invalid_task_never_opens_the_vault(check, problem):
    c = check
    target = c.task["target"]
    if problem == "changed_id":
        target["deployment_instance_id"] = str(uuid4())
    elif problem == "changed_generation":
        target["generation"] = True
    elif problem == "wrong_machine":
        target["credential_id"] = str(uuid4())
    elif problem == "old_poll":
        c.late = True
    elif problem == "mixed_job":
        c.task["from_ms"] = 123
    elif problem == "tamper":
        c.tamper = True
    elif problem == "missing_digest":
        c.task["request_id"] = str(uuid4())
    elif problem == "wrong_purpose":
        c.task["purpose"] = "withdraw"
    elif problem == "other_signature":
        c.domain = capital_recovery.DOMAIN
    elif problem == "expired":
        c.task["expires_at"] = c.task["issued_at"]
    elif problem == "too_long":
        c.task["expires_at"] += 1
    else:
        target["trading_mode"] = "testnet"
    with pytest.raises((ValueError, InvalidSignature)):
        c.worker.poll(c.stop)
    assert not c.responses
    c.worker.verifier.vault.vault.decrypt.assert_not_called()
    c.transport.assert_not_called()


@pytest.mark.parametrize(
    "problem",
    [
        "trade_enabled",
        "reenabled",
        "withdrawals",
        "unknown",
        "ambiguous",
        "missing",
        "uid",
        "uid_changed",
        "position",
        "order",
        "condition",
        "new_order",
        "malformed",
        "empty_assets",
        "drift",
        "clock",
        "vault_changed",
        "pending_probe",
        "inactive",
        "network",
    ],
)
def test_no_partial_or_ambiguous_result_can_establish_vacancy(check, problem, capsys):
    c = check
    data = c.venue.responses
    original = data[PERMISSIONS].copy()
    if problem == "trade_enabled":
        data[PERMISSIONS]["enableFutures"] = True
    elif problem == "reenabled":
        data[PERMISSIONS] = lambda n: {**original, "enableFutures": n == 3}
    elif problem == "withdrawals":
        data[PERMISSIONS]["enableWithdrawals"] = True
    elif problem == "unknown":
        data[PERMISSIONS]["newAuthority"] = True
    elif problem == "ambiguous":
        data[PERMISSIONS]["newAuthority"] = 0
    elif problem == "missing":
        del data[PERMISSIONS]["enableFutures"]
    elif problem == "uid":
        data[ACCOUNT] = {"uid": 4321}
    elif problem == "uid_changed":
        data[ACCOUNT] = lambda n: {"uid": 123 if n == 1 else 4321}
    elif problem == "position":
        data[POSITIONS]["positions"] = [
            {"symbol": "OTHERUSDT", "positionSide": "BOTH", "positionAmt": "-1"}
        ]
    elif problem == "order":
        data[ORDERS] = [{"clientOrderId": "working", "symbol": "OTHERUSDT"}]
    elif problem == "condition":
        data[CONDITIONAL] = [{"clientAlgoId": "stop", "symbol": "OTHERUSDT"}]
    elif problem == "new_order":
        data[ORDERS] = lambda n: (
            [] if n == 1 else [{"clientOrderId": "late", "symbol": "OTHERUSDT"}]
        )
    elif problem == "malformed":
        data[CONDITIONAL] = {}
    elif problem == "empty_assets":
        data[POSITIONS]["assets"] = []
    elif problem == "drift":
        data[POSITIONS] = lambda n: {
            "assets": [{"asset": "USDT", "walletBalance": str(n)}],
            "positions": [],
        }
    elif problem == "clock":
        data["/fapi/v1/time"] = {"serverTime": STAMP - 60000}
    elif problem == "vault_changed":
        c.worker.verifier.vault.vault.decrypt.return_value["api_key"] = "replacement"
    elif problem == "pending_probe":
        with closing(sqlite3.connect(c.worker.verifier.database)) as db, db:
            db.execute("CREATE TABLE order_probe_execution(closed TEXT)")
            db.execute("INSERT INTO order_probe_execution VALUES(NULL)")
    elif problem == "inactive":
        c.worker.verifier.client.verify_active.side_effect = RuntimeError("sensitive-secret")
    else:
        data[ORDERS] = Mock(side_effect=TimeoutError("sensitive-secret"))
    assert not c.worker.poll(c.stop)
    assert len(c.responses) == 1 and c.responses[0]["observation"] is None
    assert "sensitive-secret" not in str(capsys.readouterr()) + json.dumps(c.responses)
    if problem in ("vault_changed", "pending_probe", "inactive"):
        c.transport.assert_not_called()


def test_stop_or_expired_job_does_not_return_a_reading(check):
    c = check

    def stop(_n):
        c.stop.set()
        return []

    c.venue.responses[ORDERS] = stop
    assert not c.worker.poll(c.stop)
    assert not c.responses
    c.stop.clear()
    c.venue.responses[ORDERS] = []
    clock = Mock(side_effect=[NOW] * 3 + [NOW + timedelta(minutes=3)] * 8)
    assert not replace(c.worker, clock=clock).poll(c.stop)
    assert not c.responses
