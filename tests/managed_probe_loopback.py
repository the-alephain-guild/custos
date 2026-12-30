"""Invoked by CR's managed_probe_custos_loopback with an ephemeral test enrollment."""

import asyncio
import json
import re
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID, uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from custos.core.credential_availability import RegisteredCapability
from custos.core.machine_credential_vault import MachineCredential, MachineCredentialHttpClient
from custos.core.managed_venue_key import ManagedVenueKey
from custos.core.order_probe_evidence import ProbeKey
from custos.core.platform_process_fence import PlatformProcessRegistry
from custos.core.probe_supervisor import Poll, configured_supervisor, recover_before_connect
from custos.engines.nautilus import binance_order_probe as adapter
from custos.engines.nautilus.binance_account_reader import VenueClock
from custos.engines.nautilus.binance_rest import BinanceRefused, BinanceRestClient
from tests.engines.nautilus.test_binance_key_restrictions import _accepted
from tests.engines.nautilus.test_binance_order_probe import Exchange
from tests.probe_policy import probe_risk
from tests.test_managed_account import job


def now():
    return datetime.now(UTC)


def clock():
    instant = now()
    return VenueClock(int(instant.timestamp()) * 1000 + instant.microsecond // 1000, 0, 1)


class Simulated(Exchange):
    def now(self):
        return now()

    def on_post(self):
        time.sleep(0.003)

    def on_cancel(self):
        pass


class MemoryConnection:
    """Exercise actual signing, response decoding and account reads with no exchange network."""

    sock = None

    def __init__(self, venue, api_key):
        self.venue = venue
        self.api_key = api_key

    def connect(self):
        pass

    def close(self):
        pass

    def request(self, method, target, headers):
        url = urlsplit(target)
        fields = dict(parse_qsl(url.query))
        assert not url.netloc
        if "X-MBX-APIKEY" in headers:
            assert headers["X-MBX-APIKEY"] == self.api_key
            assert fields.pop("recvWindow") == "5000"
            assert fields.pop("timestamp").isdigit()
            assert fields.pop("signature")
        else:
            assert method == "GET"
        status = 200
        if method == "GET":
            for name in ("startTime", "endTime", "limit", "orderId"):
                if name in fields:
                    fields[name] = int(fields[name])
            try:
                payload = self.venue.get(url.path, fields).payload
            except BinanceRefused as err:
                status = err.status
                payload = {"code": err.code}
        else:
            if method == "POST":
                self.venue.client_id = fields["newClientOrderId"]
                assert re.fullmatch("op1-[a-f0-9]{32}", self.venue.client_id)
            else:
                fields["orderId"] = int(fields["orderId"])
            self.venue.send(method, url.path, fields, within_secs=5)
            payload = {"orderId": 77}
        self.response = SimpleNamespace(
            status=status, headers={}, length=0, read1=BytesIO(json.dumps(payload).encode()).read1
        )

    def getresponse(self):
        return self.response


def exercise(data, root, patch):
    port = data["port"]
    assert type(port) is int and 1024 < port <= 65535
    case = data["case"]
    # Test-only seeds match the synthetic signing identities in CR's fixture.
    first_launch = data.get("first_launch") is True
    identity = MachineCredential(
        case["tenant_id"],
        UUID(case["runner_id"]),
        UUID(data["credential_id"]),
        data["version"],
        datetime.fromisoformat(data["expires"]),
        data["key_id"],
        data["credential"],
        bytes([41 if first_launch else 7]) * 32,
    )
    client = MachineCredentialHttpClient(f"http://127.0.0.1:{port}", identity)
    registered = RegisteredCapability(
        data["capability_id"],
        data["capability_version"],
        data["manifest_digest"],
        str(UUID(data["engine_id"])) if first_launch else str(uuid4()),
        ProbeKey(identity.machine_key_id, identity.public_key_bytes),
    )
    control = ProbeKey(
        "probe-test",
        Ed25519PrivateKey.from_private_bytes(bytes([81]) * 32).public_key().public_bytes_raw(),
    )
    # The account reader, permission reader, secret vault and venue are simulated.
    verifier, account, restrictions = job.__wrapped__(root, patch)
    verifier = replace(
        verifier,
        control=control,
        registered=registered,
        client=client,
        scope_id=UUID(case["credential_scope_id"]),
    )
    venue = Simulated(SimpleNamespace(current=SimpleNamespace(venue_order_id="77")))
    if first_launch:
        # Match the isolated daemon's vault and UID. No real venue credentials
        # or transport are accepted by this peer.
        from tests.test_nt_trading_node_host import _credential

        account.account_uid.return_value.value = 700000001
        venue.answers["/api/v3/account"] = {"uid": 700000001}
        verifier.vault.decrypt.return_value = dict(_credential(), scope_digest="f" * 64)
    else:
        verifier.vault.decrypt.return_value["api_secret"] = "test-only"
    api_key = verifier.vault.decrypt.return_value["api_key"]
    verifier = replace(
        verifier,
        vault=ManagedVenueKey(
            verifier.vault,
            verifier.database,
            identity.tenant_id,
            str(identity.runner_id),
            str(verifier.scope_id),
        ),
    )

    def transport(**options):
        return BinanceRestClient(
            **options, connection=lambda _host, _timeout: MemoryConnection(venue, api_key)
        )

    patch.setattr(adapter, "BinanceRestClient", transport)
    patch.setattr(
        adapter,
        "BinanceKeyRestrictionsReader",
        lambda credential, proxy: SimpleNamespace(read=_accepted),
    )
    registry = PlatformProcessRegistry.initialize(root / "registry", host_scope_id=uuid4())
    try:
        asyncio.run(run_probe(verifier, account, registry, venue, data, restrictions))
    finally:
        registry.close()


async def run_probe(verifier, account, registry, venue, data, restrictions):
    assert verifier.refresh(now=now()) == "awaiting_probe"
    account.clock.return_value.value = clock()
    store = probe_risk(verifier).store
    admission = SimpleNamespace(probe_refusal=AsyncMock(return_value=None), alarms=Mock())

    def configure(enabled):
        service = configured_supervisor(
            verifier,
            enabled=enabled,
            registry=registry,
            store=store,
            admission=admission,
            stop=asyncio.Event(),
        )
        assert service is not None
        return service

    service = configure(True)
    if data.get("preflight_only"):
        assert await asyncio.to_thread(service.poll) == Poll("awaiting_approval", False)
        assert len(venue.sent) == len(venue.cancelled) == 0
        return
    # Lose the POST reply, restart without permission to dispatch, and cancel
    # before contacting the control plane. Only the recorded order is queried.
    venue.fail = "lost"
    if data.get("first_launch"):
        deadline = time.monotonic() + 300
        while True:
            account.clock.return_value.value = clock()
            state = await asyncio.to_thread(service.poll)
            if state != Poll("awaiting_approval", False):
                assert state == Poll("unavailable", True), state
                break
            assert time.monotonic() < deadline
            assert not venue.sent and not venue.cancelled
            await asyncio.sleep(1)
    else:
        assert await asyncio.to_thread(service.poll) == Poll("unavailable", True)
    assert len(venue.sent) == 1 and not venue.cancelled
    venue.fail = ""
    assert await asyncio.to_thread(recover_before_connect, verifier, registry)
    admission.probe_refusal.side_effect = AssertionError("recovery asked for new admission")
    recovery = configure(False)
    assert await asyncio.to_thread(recovery.poll) == Poll("handed_off", False)
    assert await asyncio.to_thread(recovery.poll) == Poll("not_admitted", False)
    assert len(venue.sent) == len(venue.cancelled) == 1
    account.clock.return_value.value = clock()
    assert verifier.refresh(now=now()) == "published"
    assert verifier.refresh(now=now() + timedelta(seconds=1)) == "current"
    if data.get("simulate_violation"):
        # Force only the read schedule to become due. Keep signed clocks real.
        with closing(sqlite3.connect(verifier.database)) as db, db:
            db.execute(
                "UPDATE account_last_check SET checked_at=?",
                ((now() - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),),
            )
        restrictions.read.return_value["enableWithdrawals"] = True
        account.clock.return_value.value = clock()
        assert verifier.refresh(now=now()) == "awaiting_probe"
        restrictions.read.return_value = _accepted()
        assert replace(verifier).refresh(now=now()) == "awaiting_probe"
        assert len(venue.sent) == len(venue.cancelled) == 1


if __name__ == "__main__":
    with TemporaryDirectory() as work, pytest.MonkeyPatch.context() as monkeypatch:
        exercise(json.load(sys.stdin), Path(work).resolve(), monkeypatch)
