"""Paired local test of a policy submitted by ARX and delivered by Crucible."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from custos.cli._daemon import _synchronize_runner_safety_policies
from custos.contracts.crucible_runner_safety_policy import CrucibleRunnerSafetyPolicyAuthenticator
from custos.core.machine_credential_vault import MachineCredential, generate_machine_identity
from custos.core.nats_client import CrucibleNatsClient
from custos.core.nats_transport import DevelopmentLocalNatsConnectionProfile
from custos.core.runner_command_intake import (
    CommandDeliveryPolicy,
    CommandIntakeCoordinator,
    CrucibleRunnerCommandAuthenticator,
)
from custos.core.runner_command_runtime import (
    RunnerCommandRuntimeCoordinator,
    RunnerCommandRuntimeStatus,
)
from custos.core.runner_control_consumer import RunnerControlConsumerV1
from custos.core.runner_fact import (
    RunnerCapabilityReceipt,
    RunnerFactIdentity,
    RunnerFactOutbox,
    RunnerStateAuthorityError,
    RunnerStateStore,
    normalize_capability_scope_bindings,
    runner_command_binding_gap,
)
from custos.core.runner_safety_policy_authority import parse_runner_safety_policy_resolution
from tests._signed_lane import PlayedDeliveries


class _NoActivation:
    """The published fixture binds risk only. No engine or venue may be used."""

    async def supervise_once(self, *args, **kwargs):
        pytest.fail("an unbound command must not start supervision")

    def __getattr__(self, name):
        pytest.fail(f"unexpected engine or artifact call: {name}")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_sandbox_policy_survives_activation_and_reopen(tmp_path: Path) -> None:
    supplied = os.environ.get("CUSTOS_SANDBOX_POLICY_FIXTURE")
    if not supplied:
        pytest.skip("requires the paired local ARX and Crucible sandbox policy tests")
    root = Path(supplied)
    assert root.is_absolute() and root.name == "delivery"
    assert root.parent.name.startswith("runner-safety-")
    assert root.parent.stat().st_mode & 0o777 == 0o700
    assert not root.is_symlink() and not (root / "confirmed.json").exists()
    offer = json.loads((root / "offer.json").read_text(encoding="utf-8"))
    tenant = offer["tenant"]
    assert tenant == "tenant-safety-lookup"
    runner = UUID(offer["runner"])
    profile = DevelopmentLocalNatsConnectionProfile(
        tenant_id=tenant, runner_id=runner, nats_url=offer["url"]
    )
    assert profile.trading_mode == "sandbox"
    private, key_id = generate_machine_identity()
    identity = RunnerFactIdentity(private, key_id)
    machine = MachineCredential(
        tenant_id=tenant,
        runner_id=runner,
        credential_id=uuid4(),
        credential_version=1,
        credential_valid_until=datetime.now(UTC) + timedelta(minutes=10),
        machine_key_id=key_id,
        machine_credential="rkc1.local-policy-fixture",
        private_key_bytes=private.private_bytes_raw(),
    )
    client = CrucibleNatsClient(
        connection_profile=profile,
        tenant_id=tenant,
        runner_id=str(runner),
        machine_credential=machine,
    )
    authenticator = CrucibleRunnerSafetyPolicyAuthenticator(
        expected_tenant_id=tenant,
        expected_runner_id=runner,
        allowed_trading_modes=frozenset({"sandbox"}),
        signature_keys={
            offer["key_id"]: Ed25519PublicKey.from_public_bytes(bytes.fromhex(offer["public_key"]))
        },
    )

    def reopen() -> RunnerStateStore:
        return RunnerStateStore(
            outbox=RunnerFactOutbox(tmp_path / "runner.sqlite3"),
            identity=identity,
            tenant_id=tenant,
            runner_id=runner,
            authority_resolver=lambda _: pytest.fail(
                "the risk-only binding cannot sign lifecycle facts"
            ),
        )

    # Bootstrapping uses the real signed outbox bytes and parser but substitutes
    # the transport of the machine API, not its verification or storage.
    class Startup:
        async def resolve_current(self, mode):
            return parse_runner_safety_policy_resolution(
                offer["resolution"],
                authenticator=authenticator,
                expected_tenant_id=tenant,
                expected_runner_id=runner,
                expected_trading_mode=mode,
            )

    store = reopen()
    decisions = []
    record = store.record_verified_runner_safety_policy

    async def observed_record(verified):
        result = await record(verified)
        decisions.append((result.decision.value, result.committed, result.policy_digest))
        return result

    store.record_verified_runner_safety_policy = observed_record
    await _synchronize_runner_safety_policies(
        authority=Startup(), state_store=store, trading_modes=["sandbox"]
    )
    first = await reopen().load_recorded_runner_safety_policy("sandbox")
    assert decisions == [("newer", True, offer["policy_digest"])]
    startup_sha = hashlib.sha256(first.exact_signed_envelope_bytes).hexdigest()
    assert startup_sha == offer["envelope_sha256"]

    # Use the published manifest's actual instance bindings. This is not
    # validation of a full machine capability receipt.
    class Scopes:
        scope_bindings = normalize_capability_scope_bindings(offer["manifest"])
        require_scope_bindings = RunnerCapabilityReceipt.require_scope_bindings

    scopes = Scopes()
    assert [binding.projector for binding in scopes.scope_bindings] == ["risk"]
    delivery_policy = CommandDeliveryPolicy()
    command_auth = CrucibleRunnerCommandAuthenticator(
        expected_tenant_id=tenant,
        expected_runner_id=runner,
        allowed_trading_modes=frozenset({"sandbox"}),
        signature_keys=authenticator.signature_keys,
    )
    no_activation = _NoActivation()
    runtime = RunnerCommandRuntimeCoordinator(
        intake=CommandIntakeCoordinator(
            authenticator=command_auth, durability=store, policy=delivery_policy
        ),
        durability=store,
        delivery_policy=delivery_policy,
        release_resolver=no_activation,
        artifact_runtime=no_activation,
        entry_point_loader=no_activation,
        credential_resolver=no_activation,
        engine_lifecycle=no_activation,
        capability_binding=lambda verified: runner_command_binding_gap(scopes, verified),
    )
    outcomes = []
    process = runtime.process

    async def observe_command(delivery):
        result = await process(delivery)
        assert result.status is RunnerCommandRuntimeStatus.DEFERRED_AWAITING_BINDING
        assert result.reason_code == "awaiting_capability_binding"
        assert result.intake.verified is not None
        command = result.intake.verified.command
        client.assert_command_binding(delivery.subject, command)
        scopes.require_scope_bindings(
            projectors=("risk",),
            trading_mode=command.trading_mode,
            deployment_instance_id=command.deployment_instance_id,
            deployment_spec_id=command.deployment_spec_id,
            deployment_spec_digest=command.deployment_spec_digest,
            strategy_id=command.strategy_id,
        )
        assert (
            str(command.deployment_instance_id) == scopes.scope_bindings[0].deployment_instance_id
        )
        outcomes.append(result.status.value)
        return result

    runtime.process = observe_command
    seen: list[str] = []

    async def after_commit(mode: str) -> None:
        stored = await reopen().load_recorded_runner_safety_policy(mode)
        seen.append(stored.policy.policy_digest)

    received = []

    async def deliveries(subscription: Any) -> AsyncIterator[Any]:
        for expected in offer["deliveries"]:
            message = await subscription.next_msg(timeout=15)
            actual = [
                message.metadata.sequence.stream,
                message.subject,
                hashlib.sha256(message.data).hexdigest(),
            ]
            assert actual == expected
            assert message.metadata.num_delivered == 1
            original_ack = message.ack

            async def ack_after_storage(msg=message, acknowledge=original_ack):
                if msg.subject == first.exact_subject:
                    assert decisions == [
                        ("newer", True, offer["policy_digest"]),
                        ("idempotent", False, offer["policy_digest"]),
                    ]
                    assert seen == [offer["policy_digest"]]
                else:
                    (identity,) = await reopen().list_recoverable_desired_command_identities()
                    assert (
                        str(identity.deployment_instance_id)
                        == scopes.scope_bindings[0].deployment_instance_id
                    )
                await acknowledge()

            with (
                patch.object(message, "ack", wraps=ack_after_storage) as ack,
                patch.object(message, "term", wraps=message.term) as term,
                patch.object(message, "nak", wraps=message.nak) as nak,
            ):
                yield message
                ack.assert_awaited_once_with()
                term.assert_not_called()
                nak.assert_not_called()
            received.append(actual)

    consumer = RunnerControlConsumerV1(
        command_runtime=runtime,
        policy_authenticator=authenticator,
        state_store=store,
        on_policy_committed=after_commit,
    )
    await asyncio.wait_for(client.connect(), timeout=10)
    try:
        subscription = await asyncio.wait_for(client.subscribe_control(), timeout=10)
        stop = asyncio.Event()
        await consumer.run(
            client=client,
            subscription=PlayedDeliveries(deliveries(subscription), stop),
            stop=stop,
        )
    finally:
        await client.close()
    assert seen == [offer["policy_digest"]]
    assert outcomes == ["deferred_awaiting_binding"]
    assert received == offer["deliveries"] and len(received) == 2
    restarted = reopen()
    (desired,) = await restarted.list_recoverable_desired_command_identities()
    assert str(desired.deployment_instance_id) == scopes.scope_bindings[0].deployment_instance_id
    assert desired.trading_mode == "sandbox"
    recorded = await restarted.load_recorded_runner_safety_policy("sandbox")
    assert recorded.exact_subject == f"crucible.runner.policy.v1.{tenant}.{runner}.sandbox"
    envelope_hash = hashlib.sha256(recorded.exact_signed_envelope_bytes).hexdigest()
    assert envelope_hash == offer["envelope_sha256"]
    event = json.loads(recorded.exact_event_bytes)
    assert event["event_id"] == offer["event_id"]
    assert event["event_type"] == "RunnerSafetyPolicyPublished"
    policy = recorded.policy
    assert policy.policy_digest == offer["policy_digest"]
    assert policy.status == "active" and policy.revision == 1
    assert policy.max_order_notional == "1234.56"
    assert policy.max_total_notional == "9000"
    assert policy.settlement_currency == "USDT"
    with pytest.raises(RunnerStateAuthorityError, match="missing"):
        await restarted.load_recorded_runner_safety_policy("testnet")
    with pytest.raises(RunnerStateAuthorityError, match="not effective"):
        await restarted.load_effective_runner_safety_policy(
            "sandbox", now=policy.effective_at - timedelta(microseconds=1)
        )
    for instant in (policy.effective_at, policy.expires_at - timedelta(microseconds=1)):
        effective = await restarted.load_effective_runner_safety_policy("sandbox", now=instant)
        assert effective.exact_signed_envelope_bytes == recorded.exact_signed_envelope_bytes
    with pytest.raises(RunnerStateAuthorityError, match="expired"):
        await restarted.load_effective_runner_safety_policy("sandbox", now=policy.expires_at)

    confirmation = {
        "deliveries": received,
        "decisions": [choice for choice, _, _ in decisions],
        "startup_sha256": startup_sha,
        "command": outcomes[0],
        "policy_digest": policy.policy_digest,
        "envelope_sha256": envelope_hash,
        "event_id": event["event_id"],
    }
    intermediate = root / "confirmed.partial"
    with intermediate.open("x", encoding="utf-8") as handle:
        json.dump(confirmation, handle)
    intermediate.rename(root / "confirmed.json")
