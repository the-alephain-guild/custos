"""An isolated runner book with a current synthetic owner-signed policy."""

from datetime import UTC, datetime, timedelta

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from custos.core.probe_risk import ProbeRisk
from custos.core.runner_fact import RunnerFactIdentity, RunnerFactOutbox, RunnerStateStore
from tests.test_runner_policy_runtime import _verified_policy


def probe_risk(verifier, max_order="20", max_total="30"):
    key = Ed25519PrivateKey.generate()
    machine = verifier.client.credential
    outbox = RunnerFactOutbox(verifier.database.parent / "probe-test-outbox.sqlite3")
    store = RunnerStateStore(
        outbox=outbox,
        identity=RunnerFactIdentity(key, "probe-test-key"),
        tenant_id=machine.tenant_id,
        runner_id=machine.runner_id,
        authority_resolver=RunnerStateStore._deny_read_only_authority,
    )
    now = datetime.now(UTC)
    policy = _verified_policy(
        key,
        tenant_id=machine.tenant_id,
        runner_id=machine.runner_id,
        trading_mode="live",
        max_order=max_order,
        max_total=max_total,
        effective_at=(now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        expires_at=(now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    store._record_verified_runner_safety_policy(policy)
    return ProbeRisk(store)
