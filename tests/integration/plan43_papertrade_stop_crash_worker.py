"""Leave a fixed Native recovery node active until the fixture kills its process."""

import asyncio
import ipaddress
import json
import os
import sys
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from nautilus_trader.adapters import papertrade

from custos.cli._daemon import _runner_fact_authority
from custos.core.local_runtime_state import RuntimeAuthorityRegistry
from custos.core.platform_process_fence import PlatformProcessRegistry
from custos.core.platform_process_identity import (
    PlatformAuthorityBinding,
    papertrade_opening_account,
)
from custos.core.runner_command_intake import CrucibleRunnerCommandAuthenticator
from custos.core.runner_fact import (
    RunnerCapabilityReceipt,
    RunnerFactIdentity,
    RunnerFactOutbox,
    RunnerStateStore,
)
from custos.engines.nautilus.papertrade_platform_opening import PapertradeClosedOpening
from tests.test_local_runtime_state import probe


async def run():
    inputs = json.load(sys.stdin)
    root = Path(inputs["root"])
    origin = inputs["origin"]
    endpoint = urlsplit(origin)
    assert endpoint.scheme == "http" and ipaddress.ip_address(endpoint.hostname).is_loopback
    cfg = json.loads(os.environ["PLAN43_MODE_NATIVE_FIXTURE"])
    receipt = RunnerCapabilityReceipt.load(root / "verified-receipt.json")
    state = RunnerStateStore(
        outbox=RunnerFactOutbox(root / "runner.sqlite3"),
        identity=RunnerFactIdentity.from_private_bytes(bytes([93]) * 32, receipt.key_id),
        tenant_id=receipt.tenant_id,
        runner_id=receipt.runner_id,
        authority_resolver=partial(_runner_fact_authority, receipt),
    )
    auth = CrucibleRunnerCommandAuthenticator(
        receipt.tenant_id,
        receipt.runner_id,
        frozenset({"live"}),
        {
            "plan43-live-opening-fixture": Ed25519PublicKey.from_public_bytes(
                bytes.fromhex(cfg["control_key"])
            )
        },
    )
    verified = auth.verify(
        subject=cfg["startup_subject"], signed_envelope_bytes=bytes.fromhex(inputs["stop_wire"])
    )
    context = state.papertrade_stop_recovery_snapshot(verified).context
    account = papertrade_opening_account(context)
    registry = PlatformProcessRegistry.open_registered(
        PlatformAuthorityBinding(
            root / "platform", UUID(inputs["registry_id"]), UUID(inputs["host_scope_id"])
        )
    )
    handoff = RuntimeAuthorityRegistry.open(root / "handoff", identity_probe=probe)
    execution_config = papertrade.PapertradeExecutionClientConfig
    data_config = papertrade.PapertradeDataClientConfig
    papertrade.PapertradeExecutionClientConfig = lambda *args, **kwargs: execution_config(
        *args, origin=origin, rpc_url=origin + "rpc", **kwargs
    )
    papertrade.PapertradeDataClientConfig = lambda: data_config(
        origin=origin, rpc_url=origin + "rpc", reference_info_url=origin + "reference"
    )
    opening = PapertradeClosedOpening(registry, state, handoff, context.authority)
    node, strategy, lease = opening.prepare_stop_recovery(
        verified,
        context,
        {
            "api_key": account.wallet_address,
            "api_secret": "0x" + "6" * 64,
            "scope_digest": context.spec["credential_scope"]["scope_digest"],
            "permission_scope": "trade_no_withdraw",
        },
    )
    cache = node.cache
    task = opening.start_stop_recovery(verified)
    async with asyncio.timeout(16):
        while not task.done():
            positions = [str(position.id) for position in cache.positions_open()]
            if positions == ["PT-9001"]:
                try:
                    source = opening._stop_observation()
                except (ValueError, RuntimeError):
                    pass
                else:
                    assert [position.position_id for position in source.positions] == positions
                    assert opening._risk_blocker.is_frozen()
                    ready = root / "recovery-owner-ready.json"
                    pending = ready.with_suffix(".tmp")
                    pending.write_text(
                        json.dumps(
                            {
                                "owner_id": str(lease.owner_id),
                                "epoch": lease.process_epoch,
                                "strategy_id": str(strategy.strategy_id),
                            }
                        )
                    )
                    pending.replace(ready)
                    break
            await asyncio.sleep(0.05)
    await task


if __name__ == "__main__":
    asyncio.run(run())
