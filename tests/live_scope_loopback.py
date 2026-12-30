"""Only ever called from the isolated first-live PostgreSQL walkthrough."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import UUID

from custos.cli import live_preparation
from custos.cli.subcommands import publish_capability
from custos.core.machine_credential_vault import MachineCredential, MachineCredentialHttpClient
from custos.core.runner_fact import (
    RunnerCapabilityReceipt,
    RunnerFactIdentity,
    capability_binding_evidence_digest,
)


async def main() -> None:
    data = json.load(sys.stdin)
    step = sys.argv[1]
    path = Path(sys.argv[2]) / "runner-capability.json"
    credential = MachineCredential(
        tenant_id=data["tenant"],
        runner_id=UUID(data["runner"]),
        credential_id=UUID(data["id"]),
        credential_version=1,
        credential_valid_until=datetime.fromisoformat(data["until"]),
        machine_key_id=data["key"],
        machine_credential=data["credential"],
        private_key_bytes=bytes.fromhex(data["fixture_private"])
        if "fixture_private" in data
        else bytes([7]) * 32,
    )
    port = data["port"]
    assert type(port) is int and 1 <= port <= 65535
    client = MachineCredentialHttpClient(f"http://127.0.0.1:{port}", credential)
    identity = RunnerFactIdentity.from_private_bytes(
        credential.private_key_bytes, credential.machine_key_id
    )
    if step == "pending":
        import hashlib

        publish_capability._write_receipt(
            path,
            {
                "schema_version": 1,
                "tenant_id": data["tenant"],
                "runner_id": data["runner"],
                "capability_version_id": data["version_id"],
                "capability_version": 1,
                "manifest_digest": data["digest"],
                "key_id": data["key"],
                "key_version": 1,
                "algorithm": "ed25519",
                "public_key_digest": hashlib.sha256(identity.public_key_bytes).hexdigest(),
                "binding_status": "validated",
                "binding_evidence_digest": capability_binding_evidence_digest(
                    data["tenant"], data["runner"], []
                ),
                "capability_manifest": data["manifest"],
                "scope_bindings": [],
            },
        )
    local = live_preparation.LocalBinding(
        UUID(data["fixture_scope"]) if "fixture_scope" in data else UUID(int=0x200),
        UUID(data["fixture_engine"]) if "fixture_engine" in data else UUID(int=0x600),
    )
    active = RunnerCapabilityReceipt.load(path)
    assert active.capability_version == 1 and not active.scope_bindings
    # The host observes a synthetic image. All HTTP and signed bodies go through the real client.
    with (
        patch.object(
            live_preparation, "observe_runtime_identity", return_value=data["manifest"]["runtime"]
        ),
        patch.object(
            publish_capability, "observe_runtime_identity", return_value=data["manifest"]["runtime"]
        ),
    ):
        if step == "pending":
            assert not live_preparation.prepare(path, active, client, identity, local)
            return
        if step == "prepare":
            original = client.post

            def lose_response(url, body, **kwargs):
                response = original(url, body, **kwargs)
                if url.endswith("live-scope-publications"):
                    raise TimeoutError("response lost after commit")
                return response

            with patch.object(client, "post", side_effect=lose_response):
                try:
                    live_preparation.prepare(path, active, client, identity, local)
                except TimeoutError:
                    assert live_preparation.draft_path(path).is_file()
                else:
                    raise AssertionError("no preparation sent")
            assert not publish_capability.pending_path(path).exists()
            return
        assert step == "confirm"
        stop, reload_scope = asyncio.Event(), asyncio.Event()
        admission = AsyncMock()
        admission.probe_refusal.return_value = None
        admission.restart_refusal.return_value = None
        await asyncio.wait_for(
            live_preparation.watch(
                path, active, client, identity, admission, stop, reload_scope, local
            ),
            timeout=15,
        )
        assert stop.is_set() and reload_scope.is_set()
        confirmed = RunnerCapabilityReceipt.load(path)
        assert confirmed.capability_version == 2 and len(confirmed.scope_bindings) == 5
        assert not live_preparation.draft_path(path).exists()
        assert not publish_capability.pending_path(path).exists()


if __name__ == "__main__":
    asyncio.run(main())
