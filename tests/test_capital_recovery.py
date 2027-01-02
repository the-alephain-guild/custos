"""Offline checks of signed recovery dispatch and information boundaries."""

import asyncio
import base64
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from custos.core import capital_recovery as recovery
from custos.core.order_probe_evidence import ProbeKey, _canonical
from custos.engines.nautilus.binance_account_reader import RecoveryStatement
from tests.test_managed_account import job as job
from tests.test_order_probe_evidence import NOW


@pytest.fixture
def scene(job, monkeypatch):
    v, account, permissions = job
    signing = Ed25519PrivateKey.generate()
    v = replace(v, control=ProbeKey("platform", signing.public_key().public_bytes_raw()))
    key = v.client.credential
    registered = v.registered
    binding = SimpleNamespace(
        projector="reconciliation",
        trading_mode="live",
        deployment_instance_id=str(uuid4()),
        deployment_spec_id=str(uuid4()),
        deployment_spec_digest="a" * 64,
    )
    capability = SimpleNamespace(
        tenant_id=key.tenant_id,
        runner_id=key.runner_id,
        key_id=key.machine_key_id,
        binding_status="validated",
        scope_bindings=(binding,),
        capability_version_id=UUID(registered.version_id),
        capability_version=registered.version,
        manifest_digest=registered.manifest_digest,
    )
    target = dict(
        tenant_id=key.tenant_id,
        trading_mode="live",
        runner_id=str(key.runner_id),
        machine_key_id=key.machine_key_id,
        credential_id=str(key.credential_id),
        credential_version=key.credential_version,
        deployment_instance_id=binding.deployment_instance_id,
        deployment_spec_id=binding.deployment_spec_id,
        deployment_spec_digest=binding.deployment_spec_digest,
        generation=1,
        capability_version_id=registered.version_id,
        capability_version=registered.version,
        manifest_digest=registered.manifest_digest,
        engine_binding_id=registered.engine_binding_id,
        credential_scope_id=str(v.scope_id),
        credential_scope_digest="b" * 64,
        binance_uid="123",
    )
    now = int(NOW.timestamp())
    task = dict(
        target=target,
        read_id=str(uuid4()),
        recovery_id=str(uuid4()),
        statement_id=str(uuid4()),
        expected_version=None,
        actor_id=str(uuid4()),
        opening_event_id=str(uuid4()),
        from_ms=(now - 1500) * 1000,
        through_ms=(now - 900) * 1000,
        issued_at=now,
        expires_at=now + 240,
    )
    monkeypatch.setattr(recovery, "venue_proxy_from_environment", lambda _: None)
    transport = Mock()
    monkeypatch.setattr(recovery, "BinanceRestClient", transport)
    monkeypatch.setattr(recovery, "BinanceAccountReader", Mock(return_value=account))
    monkeypatch.setattr(recovery, "BinanceKeyRestrictionsReader", Mock(return_value=permissions))
    account.recovery_statement.side_effect = lambda **args: SimpleNamespace(
        value=RecoveryStatement(**args, statement="normalized")
    )
    test = SimpleNamespace(
        worker=replace(recovery.configured_worker(v, capability), clock=lambda: NOW),
        v=v,
        account=account,
        task=task,
        target=target,
        responses=[],
        stop=asyncio.Event(),
        transport=transport,
        tamper=False,
        old=False,
    )

    def post(path, body, *, correlation_id, **deployment):
        if path == recovery.POLL:
            assert body == dict(
                schema_version=1, trading_mode="live", credential_scope_id=str(v.scope_id)
            )
            document = dict(
                schema_version=1,
                poll_id=str(uuid4() if test.old else correlation_id),
                job=test.task,
            )
            signature = signing.sign(recovery.DOMAIN + _canonical(document))
            if test.tamper:
                document["job"]["target"]["binance_uid"] = "456"
            return dict(
                body=document,
                key_id=v.control.key_id,
                signature=base64.b64encode(signature).decode(),
            )
        assert path == recovery.ANSWER
        assert all(
            deployment[k] == body[k] == target[k]
            for k in ("deployment_instance_id", "deployment_spec_id", "deployment_spec_digest")
        )
        test.responses.append(body)
        return dict(schema_version=1, read_id=body["read_id"])

    v.client.post.side_effect = post
    return test


def test_two_reviews_two_independent_reads(scene):
    s = scene
    assert s.worker.poll(s.stop)
    s.task.update(actor_id=str(uuid4()), read_id=str(uuid4()), expected_version=1)
    assert s.worker.poll(s.stop)
    assert len({a["read_id"] for a in s.responses}) == 2
    assert all(a["statement"] == "normalized" for a in s.responses)
    assert s.account.recovery_statement.call_count == 2
    assert s.v.client.verify_active.call_count == 2
    assert s.transport.return_value.reads.call_count == 2
    s.account.recovery_statement.assert_called_with(
        trading_mode="live",
        account_uid=123,
        from_ms=s.task["from_ms"],
        through_ms=s.task["through_ms"],
    )
    s.task = None
    assert not s.worker.poll(s.stop)
    assert s.v.vault.decrypt.call_count == 2


@pytest.mark.parametrize(
    "field,value",
    [
        ("trading_mode", "testnet"),
        ("tenant_id", "other"),
        ("credential_version", True),
        ("machine_key_id", "other"),
        ("generation", 0),
        ("capability_version_id", str(uuid4())),
        ("capability_version", True),
        ("manifest_digest", "e" * 64),
        ("credential_id", str(uuid4())),
        ("engine_binding_id", str(uuid4())),
        ("deployment_instance_id", str(uuid4())),
        ("deployment_spec_id", str(uuid4())),
        ("deployment_spec_digest", "d" * 64),
        ("credential_scope_id", str(uuid4())),
        ("binance_uid", "01"),
        ("binance_uid", str(2**53)),
        ("unexpected", "field"),
    ],
)
def test_foreign_task_refused_before_decryption(scene, field, value):
    scene.target[field] = value
    with pytest.raises(ValueError):
        scene.worker.poll(scene.stop)
    scene.v.vault.decrypt.assert_not_called()
    assert not scene.responses


@pytest.mark.parametrize(
    "problem", ["expired", "too_long", "old", "tamper", "late", "revoked", "unbound", "duplicate"]
)
def test_only_a_fresh_bound_request_for_this_poll_can_read(scene, problem):
    s = scene
    if problem == "expired":
        s.task.update(issued_at=int(NOW.timestamp()) - 240, expires_at=int(NOW.timestamp()))
    elif problem == "too_long":
        s.task["expires_at"] += 1
    elif problem == "late":
        s.task["through_ms"] = int(NOW.timestamp()) * 1000 - 1
    elif problem == "revoked":
        s.worker.capability.binding_status = "revoked"
    elif problem == "unbound":
        s.worker.capability.scope_bindings = ()
    elif problem == "duplicate":
        s.worker.capability.scope_bindings *= 2
    else:
        setattr(s, problem, True)
    with pytest.raises((ValueError, InvalidSignature)):
        s.worker.poll(s.stop)
    s.v.vault.decrypt.assert_not_called()
    assert not s.responses


@pytest.mark.parametrize("problem", ["scope", "permissions", "inactive", "uid", "venue"])
def test_errors_do_not_forward_secrets_or_partial_bookings(scene, problem, capsys):
    s = scene
    if problem == "scope":
        s.target["credential_scope_digest"] = "e" * 64
    elif problem == "permissions":
        s.v.vault.decrypt.return_value["permission_scope"] = "withdraw"
    elif problem == "inactive":
        s.v.client.verify_active.side_effect = RuntimeError("private")
    elif problem == "uid":
        s.account.recovery_statement.side_effect = lambda **args: SimpleNamespace(
            value=RecoveryStatement(**{**args, "account_uid": 456}, statement="private")
        )
    else:
        s.account.recovery_statement.side_effect = RuntimeError("private")
    assert not s.worker.poll(s.stop)
    assert s.responses[0]["statement"] is None
    assert "private" not in repr((s.responses, capsys.readouterr()))
    if problem in {"scope", "permissions", "inactive"}:
        s.transport.assert_not_called()


@pytest.mark.parametrize("stop", [True, False])
def test_stop_or_expiry_discards_in_flight_result(scene, stop):
    s = scene
    times = [NOW, NOW] if stop else [NOW, NOW, NOW + timedelta(seconds=240)]

    def observed(**args):
        if stop:
            s.stop.set()
        return SimpleNamespace(value=RecoveryStatement(**args, statement="normalized"))

    s.account.recovery_statement.side_effect = observed
    assert not replace(s.worker, clock=Mock(side_effect=times)).poll(s.stop)
    assert not s.responses
