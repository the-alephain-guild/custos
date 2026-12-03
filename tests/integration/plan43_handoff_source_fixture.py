"""Prepare the local side of a shared Plan 43 owner and Native fixture."""

from __future__ import annotations

import hashlib
import json
import sys
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

from custos_toolkit.contracts.strategy_execution import canonical_json_bytes

from custos.core.local_runtime_state import RuntimeAuthorityRegistry
from custos.core.runtime_authority import RuntimeAccountIdentity
from custos.core.runtime_handoff import RuntimeHandoffRequest, SourceStopWitness
from custos.core.runtime_handoff_commit import HandoffPreparedIdentity
from tests.test_local_runtime_state import probe, stores
from tests.test_runtime_handoff import flat_witness, session_witness


def run(stage: str, directory: Path, payload: dict) -> bytes:
    account = RuntimeAccountIdentity(**payload["account"])
    root = directory / "control"
    if stage == "init":
        registry = RuntimeAuthorityRegistry.initialize(root, identity_probe=probe)
        return canonical_json_bytes(
            {"registry_id": str(registry.registry_id), "run_id": str(uuid4())}
        )

    registry = RuntimeAuthorityRegistry.open(root, identity_probe=probe)
    if stage == "retire":
        fields = payload["request"]
        for field in ("transfer_id", "control_registry_id", "source_run_id", "target_run_id"):
            fields[field] = UUID(fields[field])
        request = RuntimeHandoffRequest(**fields)
        recorded_at = int(time.time())
        with registry.claim(
            account,
            run_id=request.source_run_id,
            permit_digest="a" * 64,
            expected_authorization_epoch=0,
            stores=stores(directory / "source"),
        ) as lease:
            session = replace(session_witness(lease), source_timestamp=recorded_at - 3)
            lease.record_source_session(session)
            lease.begin_handoff_drain(request, freeze=lambda: None)
            lease.retire(
                handoff_stop=SourceStopWitness(
                    checkpoint=replace(session, source_block=103, source_timestamp=recorded_at - 2),
                    trading_covered_block=104,
                )
            )
        witness = replace(
            flat_witness(),
            native_timestamp=recorded_at,
            public_timestamp=recorded_at,
            finalized_timestamp=recorded_at - 1,
        )
        source = registry.read_handoff_source(account)
        with registry.account_guard(account) as guard:
            guard.record_verified_flat(source, registry.read(account), witness, maximum_age=15)
            return guard.prepare_handoff().boundary

    assert stage == "commit"
    document = payload["prepared"]
    prepared = HandoffPreparedIdentity(
        tenant_id=document["target_descriptor"]["tenant_id"],
        target_runner_id=UUID(document["target_descriptor"]["target_runner_id"]),
        promotion_id=UUID(document["promotion_id"]),
        deployment_spec_id=UUID(document["deployment_spec_id"]),
        deployment_spec_sha256=document["deployment_spec_sha256"],
        review_sha256=document["review_sha256"],
        source_boundary_sha256=document["source_boundary_sha256"],
        prepared_receipt_sha256=hashlib.sha256(payload["prepared_raw"].encode()).hexdigest(),
        issued_at_unix=document["issued_at_unix"],
        expires_at_unix=document["expires_at_unix"],
    )
    with registry.account_guard(account) as guard:
        checkpoint = guard.prepare_handoff()
        # The preceding authorization fixture has a deterministic approval clock.
        committed_at = max(prepared.issued_at_unix, checkpoint.recorded_flat.public_timestamp)
        assert committed_at < prepared.expires_at_unix
        fresh = replace(
            checkpoint.recorded_flat,
            native_timestamp=committed_at,
            public_timestamp=committed_at,
            finalized_timestamp=committed_at,
        )
        with patch("custos.core.local_runtime_state.time.time", return_value=committed_at):
            receipt = guard.commit_handoff(checkpoint, prepared, fresh, maximum_age=15)
        return receipt.canonical_payload().encode()


if __name__ == "__main__":
    stage, root = sys.argv[1:]
    directory = Path(root)
    payload = json.loads((directory / f"{stage}.request.json").read_bytes())
    with (directory / f"{stage}.response.json").open("xb") as response:
        response.write(run(stage, directory, payload))
