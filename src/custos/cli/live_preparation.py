"""Bind an idle, dedicated execution node to its first approved live instance."""

from __future__ import annotations

import asyncio
import base64
import fcntl
import hashlib
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4, uuid5

from custos.cli.subcommands.publish_capability import (
    _is_key_start,
    _is_lower_sha256,
    _write_receipt,
    confirm_pending_live,
    draft_path,
    pending_path,
)
from custos.core.live_admission import LiveAdmission
from custos.core.machine_credential_vault import MachineCredentialError, MachineCredentialHttpClient
from custos.core.runner_fact import (
    RunnerCapabilityReceipt,
    RunnerFactError,
    RunnerFactIdentity,
    capability_scope_binding_values,
    normalize_capability_scope_bindings,
)
from custos.core.runtime_identity import OCI_IMAGE, observe_runtime_identity

log = logging.getLogger(__name__)
_PROJECTORS = {"deployment_lifecycle", "risk", "health", "reconciliation", "settlement"}


@dataclass(frozen=True)
class LocalBinding:
    credential_scope_id: UUID
    engine_binding_id: UUID

    def require_match(self, document: dict) -> None:
        if (
            self.credential_scope_id.int == 0
            or self.engine_binding_id.int == 0
            or document.get("credential_scope_id") != str(self.credential_scope_id)
            or document.get("engine_binding_id") != str(self.engine_binding_id)
        ):
            raise RunnerFactError("live assignment belongs to another account or engine")


def _validate(task: dict, active: RunnerCapabilityReceipt) -> UUID:
    """Only the five scopes may change. Never accept runtime or contract changes here."""
    spec = UUID(task["deployment_spec_id"])
    version = uuid5(spec, "crucible.runner_capability.scope.v1")
    instance = uuid5(spec, "crucible.live.initial_instance.v1")
    manifest = task["manifest"]
    bindings = normalize_capability_scope_bindings(manifest)
    base = {
        k: v for k, v in manifest.items() if k not in {p + "_scope_bindings" for p in _PROJECTORS}
    }
    if (
        active.scope_bindings
        or spec.int == 0
        or UUID(task["promotion_id"]).int == 0
        or task["capability_version_id"] != str(version)
        or type(task["capability_version"]) is not int
        or task["capability_version"] != active.capability_version + 1
        or base != active.capability_manifest
        or len(bindings) != len(_PROJECTORS)
        or {b.projector for b in bindings} != _PROJECTORS
        or any(
            b.trading_mode != "live"
            or b.deployment_spec_id != str(spec)
            or b.deployment_instance_id != str(instance)
            or b.deployment_spec_digest != bindings[0].deployment_spec_digest
            or b.strategy_id != bindings[0].strategy_id
            for b in bindings
        )
    ):
        raise RunnerFactError("invalid live scope assignment")
    return version


def prepare(
    path: Path,
    active: RunnerCapabilityReceipt,
    client: MachineCredentialHttpClient,
    identity: RunnerFactIdentity,
    local: LocalBinding,
) -> bool:
    """Retain the exact request before sending so a lost response cannot strand the node."""
    descriptor = os.open(path.resolve().parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        draft = draft_path(path)
        pending = pending_path(path)
        if any(p.is_symlink() for p in (path, draft, pending)):
            raise RunnerFactError("invalid live preparation path")
        if RunnerCapabilityReceipt.load(path) != active or active.scope_bindings:
            raise RunnerFactError("live preparation requires the current unbound authority")
        if pending.exists():
            local.require_match(json.loads(pending.read_bytes()))
            draft.unlink(missing_ok=True)
            return True
        if draft.exists():
            task = json.loads(draft.read_bytes())
        else:
            task = client.post(
                "/api/v1/runner/live-preparations",
                {"runner_id": str(active.runner_id)},
                correlation_id=uuid4(),
            )["preparation"]
            if task is None:
                return False
        observed = observe_runtime_identity(os.environ)
        if (
            not isinstance(task, dict)
            or observed["distribution"] != OCI_IMAGE
            or observed != active.capability_manifest["runtime"]
            or active.key_id != identity.key_id
            or hashlib.sha256(identity.public_key_bytes).hexdigest() != active.public_key_digest
        ):
            raise RunnerFactError("live assignment belongs to another runtime or key")
        local.require_match(task)
        version = _validate(task, active)
        operation = uuid5(version, "crucible.runner_capability.prepare_live.v1")
        manifest = task["manifest"]
        request = identity.publication_request(
            tenant_id=active.tenant_id,
            runner_id=active.runner_id,
            capability_manifest=manifest,
            capability_version=task["capability_version"],
            capability_version_id=version,
            idempotency_key=operation,
        )
        if not draft.exists():
            _write_receipt(draft, task)
        response = client.post(
            "/api/v1/runner/live-scope-publications", request.body, correlation_id=uuid4()
        )
        expected = {
            "runner_id": str(active.runner_id),
            "capability_version_id": str(version),
            "capability_version": task["capability_version"],
            "manifest_digest": request.manifest_digest,
            "key_id": identity.key_id,
            "key_version": 1,
            "public_key_digest": active.public_key_digest,
            "proof_digest": hashlib.sha256(
                base64.b64decode(request.body["proof_signature_base64"], validate=True)
            ).hexdigest(),
            "binding_status": "pending_projection",
            "binding_evidence_digest": None,
            "restart_required": True,
        }
        if (
            any(
                type(response.get(k)) is not type(v) or response[k] != v
                for k, v in expected.items()
            )
            or not _is_lower_sha256(response.get("key_authority_digest"))
            or not _is_key_start(response.get("valid_from"))
        ):
            raise RunnerFactError("live preparation response differs from signed scope")
        _write_receipt(
            pending,
            {
                **expected,
                "schema_version": 1,
                "credential_scope_id": str(local.credential_scope_id),
                "engine_binding_id": str(local.engine_binding_id),
                "tenant_id": active.tenant_id,
                "publication_id": str(operation),
                "algorithm": "ed25519",
                "capability_manifest": manifest,
                "scope_bindings": capability_scope_binding_values(
                    normalize_capability_scope_bindings(manifest)
                ),
                "valid_from": response["valid_from"],
                "key_authority_digest": response["key_authority_digest"],
            },
        )
        draft.unlink(missing_ok=True)
        return True
    finally:
        os.close(descriptor)


async def watch(
    path: Path,
    active: RunnerCapabilityReceipt,
    client: MachineCredentialHttpClient,
    identity: RunnerFactIdentity,
    admission: LiveAdmission,
    stop: asyncio.Event,
    reload: asyncio.Event,
    local: LocalBinding,
) -> None:
    """Stop only the unbound session after the projected scope is confirmed."""
    while not stop.is_set():
        delay = 15
        try:
            if await admission.probe_refusal() is None:
                if await _finish_thread(prepare, path, active, client, identity, local):
                    delay = 5
                    if not stop.is_set() and await admission.restart_refusal() is None:
                        await _finish_thread(
                            confirm_pending_live,
                            path,
                            active.tenant_id,
                            active.runner_id,
                            client,
                            identity,
                        )
                        if not stop.is_set():
                            reload.set()
                            stop.set()
                        return
        except (
            OSError,
            MachineCredentialError,
            RunnerFactError,
            ValueError,
            KeyError,
            TypeError,
        ) as error:
            log.warning("live_scope_waiting", extra={"reason": type(error).__name__})
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
        except TimeoutError:
            pass


async def _finish_thread(fn, *args):
    task = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.shield(task)
        raise
