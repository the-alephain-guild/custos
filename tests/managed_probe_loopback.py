"""Invoked by CR's managed_probe_custos_loopback with an ephemeral test enrollment."""

import json
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from custos.core.credential_availability import RegisteredCapability
from custos.core.machine_credential_vault import MachineCredential, MachineCredentialHttpClient
from custos.core.managed_probe import FinalObservation, ManagedProbe
from custos.core.order_probe_evidence import ConfirmedProbe, ProbeKey
from custos.core.order_probe_execution import Execution, OrderRead, Proposal
from custos.engines.nautilus.binance_account_reader import VenueClock
from tests.engines.nautilus.test_binance_key_restrictions import _accepted
from tests.test_managed_account import job
from tests.test_order_probe_rehearsal import VENUE


def now():
    return datetime.now(UTC)


def clock():
    instant = now()
    return VenueClock(int(instant.timestamp()) * 1000 + instant.microsecond // 1000, 0, 1)


class Simulated:
    sent = 0
    canceled = 0

    def has_live_instance(self, uid):
        assert uid == VENUE.binance_uid
        return False

    def clock_sample(self):
        return clock()

    def observe(self, instrument, since, client_order_id):
        assert instrument == VENUE.instrument
        return Proposal(VENUE, _accepted(), "1.9", "6", True, True)

    def submit_post_only(self, order):
        assert not self.sent
        self.sent += 1
        self.submitted = now()
        self.order = OrderRead(
            order.client_order_id,
            "test-order-101",
            order.instrument,
            VENUE.binance_uid,
            "open",
            "0",
            0,
            "0",
            order.side,
            order.price,
            order.quantity,
            "limit",
            "GTX",
        )

    def lookup(self, instrument, client_order_id):
        assert self.order.instrument == instrument and self.order.client_order_id == client_order_id
        return self.order

    def cancel(self, instrument, client_order_id):
        self.order = replace(self.lookup(instrument, client_order_id), status="canceled")
        self.canceled += 1

    def final_observation(self, instrument, client_order_id):
        return FinalObservation(self.lookup(instrument, client_order_id), self.submitted, 0, True)


def exercise(data, root, patch):
    port = data["port"]
    assert type(port) is int and 1024 < port <= 65535
    case, approval = data["case"], data["approval"]
    expected = ConfirmedProbe(
        case["tenant_id"],
        case["runner_id"],
        case["credential_scope_id"],
        case["credential_scope_digest"],
        VENUE.binance_uid,
        approval["approval_id"],
        str(uuid4()),
        approval["approval_digest"],
    )
    # Test-only seeds match the synthetic signing identities in CR's fixture.
    identity = MachineCredential(
        expected.tenant_id,
        UUID(expected.runner_id),
        UUID(data["credential_id"]),
        data["version"],
        datetime.fromisoformat(data["expires"]),
        data["key_id"],
        data["credential"],
        bytes([7]) * 32,
    )
    client = MachineCredentialHttpClient(f"http://127.0.0.1:{port}", identity)
    registered = RegisteredCapability(
        data["capability_id"],
        data["capability_version"],
        data["manifest_digest"],
        str(uuid4()),
        ProbeKey(identity.machine_key_id, identity.public_key_bytes),
    )
    control = ProbeKey(
        "probe-test",
        Ed25519PrivateKey.from_private_bytes(bytes([81]) * 32).public_key().public_bytes_raw(),
    )
    # The account reader, permission reader, secret vault and venue are simulated.
    verifier, account, _ = job.__wrapped__(root, patch)
    verifier = replace(
        verifier,
        control=control,
        registered=registered,
        client=client,
        scope_id=UUID(expected.credential_scope_id),
    )
    venue = Simulated()
    assert verifier.refresh(now=now()) == "awaiting_probe"
    for _ in range(2):
        worker = ManagedProbe(Execution(expected, verifier, now), venue)
        assert worker.advance(data["signed_approval"]) == "handed_off"
    assert venue.sent == venue.canceled == 1
    verifier.vault.decrypt.assert_not_called()
    account.clock.return_value.value = clock()
    assert verifier.refresh(now=now()) == "published"
    assert verifier.refresh(now=now() + timedelta(seconds=1)) == "current"


if __name__ == "__main__":
    with TemporaryDirectory() as work, pytest.MonkeyPatch.context() as monkeypatch:
        exercise(json.load(sys.stdin), Path(work), monkeypatch)
