"""A positive opening with live-mode contracts in a private temporary store."""

from dataclasses import replace

import pytest

pytest.importorskip("nautilus_trader")

from custos.contracts.deployment import canonical_deployment_spec_digest
from custos.engines.nautilus import host as host_module
from tests.engines.nautilus.test_runner_safety_execution_boundary import _GatedStrategy
from tests.fixtures.toolkit_identity import release_artifact, running
from tests.integration.binance_opening_loopback import (
    ACCOUNT_UID,
    BALANCE,
    observe_release,
    opening_host,
    record_start,
)
from tests.test_binance_opening_host import MANIFEST_DIGEST, manifest
from tests.test_live_admission_runtime import live_command
from tests.test_nt_trading_node_host import _FactCapabilityReceipt, _StrategyDouble
from tests.test_runner_fact_store import _runner_authority, _runner_fact_store
from tests.test_runner_opening_release_command import local_release, record_desired, signed


async def test_signed_live_opening_on_a_fenced_host(tmp_path, monkeypatch):
    def set_account(event):
        payload = event["payload"]
        spec = payload["deployment_spec"]
        spec["execution_config"]["nautilus_config"] = {"venue": {"binance_uid": str(ACCOUNT_UID)}}
        payload["deployment_spec_digest"] = canonical_deployment_spec_digest(spec)

    verified = live_command(mutate_event=set_account)[2]
    capability = _FactCapabilityReceipt()
    capability.runner_id = verified.command.runner_id
    capability.capability_manifest = manifest()
    capability.manifest_digest = MANIFEST_DIGEST
    _, store = _runner_fact_store(tmp_path / "state.sqlite3")
    store._authority_resolver = lambda v: replace(
        _runner_authority(v),
        capability_version_id=capability.capability_version_id,
        capability_version=capability.capability_version,
        capability_manifest_digest=MANIFEST_DIGEST,
        strategy_id=v.command.strategy_id,
    )
    await record_desired(store, verified)

    class Strategy(_StrategyDouble, _GatedStrategy):
        pass

    spec = verified.command.to_runtime_spec().model_dump(mode="python")
    monkeypatch.setattr(host_module, "registered_native_strategy_id", lambda _: "Opening-000")
    artifact = release_artifact(lambda: Strategy(spec))
    async with opening_host(tmp_path, store, verified, capability, artifact, running()) as host:
        equity = await record_start(host, store, verified, "opening")
        auth, subject, event = local_release(verified)
        event["payload"].update(
            basis_amount=BALANCE,
            opening_valuation_event_id=equity["event_id"],
            account_identity=equity["account_inventory"]["observations"]["identity"]["rows"][0],
        )
        event["occurred_at"] = event["payload"]["issued_at"] = equity["observed_at"]
        await store.record_opening_release(
            auth, subject=subject, signed_envelope=signed(subject, event)
        )
        fact = await observe_release(host, store, verified, auth, capability)
        assert fact["release_id"] == event["payload"]["release_id"]
