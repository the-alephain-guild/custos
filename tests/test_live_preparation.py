"""The automatic handoff must not alter what a dedicated node declares."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4, uuid5

import pytest

from custos.cli import _daemon, live_preparation
from custos.core import runtime_admission
from custos.core.runner_fact import RunnerFactError
from tests.test_publish_capability import CAPABILITY_MANIFEST_PATH


def task_and_node():
    manifest = json.loads(CAPABILITY_MANIFEST_PATH.read_text())
    base = {k: v for k, v in manifest.items() if not k.endswith("_scope_bindings")}
    active = SimpleNamespace(capability_manifest=base, capability_version=1, scope_bindings=())
    spec = UUID(manifest["health_scope_bindings"][0]["deployment_spec_id"])
    instance = str(uuid5(spec, "crucible.live.initial_instance.v1"))
    for name, rows in manifest.items():
        if name.endswith("_scope_bindings"):
            rows[0]["trading_mode"] = "live"
            rows[0]["deployment_instance_id"] = instance
            if "resource_id" in rows[0]:
                rows[0]["resource_id"] = instance
    return {
        "promotion_id": str(uuid4()),
        "deployment_spec_id": str(spec),
        "capability_version": 2,
        "capability_version_id": str(uuid5(spec, "crucible.runner_capability.scope.v1")),
        "manifest": manifest,
    }, active


@pytest.mark.parametrize(
    "field",
    [
        "strategy_id",
        "deployment_instance_id",
        "deployment_spec_id",
        "deployment_spec_digest",
        "trading_mode",
        "contract",
        "version",
        "projector",
    ],
)
def test_decline_a_scope_that_differs_from_the_review(field):
    task, node = task_and_node()
    assert live_preparation._validate(task, node) == UUID(task["capability_version_id"])
    risk = task["manifest"]["risk_scope_bindings"][0]
    if field == "contract":
        task["manifest"]["contract"] = "changed"
    elif field == "version":
        task["capability_version"] += 1
    elif field == "projector":
        del task["manifest"]["settlement_scope_bindings"]
    elif field == "trading_mode":
        risk[field] = "sandbox"
    elif field == "deployment_spec_digest":
        risk[field] = "b" * 64
    else:
        risk[field] = str(uuid4())
    with pytest.raises(RunnerFactError):
        live_preparation._validate(task, node)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "quit_during_reload,accepted", [(True, True), (False, True), (False, False)]
)
async def test_shutdown_wins_and_readmission_precedes_new_session(
    monkeypatch, quit_during_reload, accepted
):
    original = SimpleNamespace(inputs=object())
    refreshed = SimpleNamespace(decision=SimpleNamespace(accepted=accepted))
    args = SimpleNamespace(runtime_admission=original, production_state_root=object())
    sessions = []

    async def session(args, terminate, reload_scope):
        sessions.append(args.runtime_admission)
        if len(sessions) == 1:
            reload_scope.set()
            if quit_during_reload:
                terminate.set()

    monkeypatch.setattr(_daemon, "_run_session", session)
    check = Mock(return_value=refreshed)
    monkeypatch.setattr(runtime_admission, "admit", check)
    if accepted:
        await _daemon.run_daemon(args)
    else:
        with pytest.raises(RuntimeError, match="reload refused"):
            await _daemon.run_daemon(args)
    if quit_during_reload:
        check.assert_not_called()
    else:
        check.assert_called_once_with(original.inputs, args.production_state_root)
    assert sessions == (
        [original, refreshed] if accepted and not quit_during_reload else [original]
    )


@pytest.mark.asyncio
async def test_refused_admission_does_not_sign(monkeypatch, tmp_path):
    stop = asyncio.Event()
    reload_scope = asyncio.Event()
    admission = AsyncMock()

    async def refuse():
        stop.set()
        return "revoked"

    admission.probe_refusal.side_effect = refuse
    prepare = Mock()
    monkeypatch.setattr(live_preparation, "prepare", prepare)
    await live_preparation.watch(
        tmp_path,
        None,
        None,
        None,
        admission,
        stop,
        reload_scope,
        live_preparation.LocalBinding(uuid4(), uuid4()),
    )
    prepare.assert_not_called()
    assert not reload_scope.is_set()


@pytest.mark.parametrize("changed", ["engine_binding_id", "credential_scope_id"])
def test_other_account_or_engine_cannot_request_signature(changed):
    local = live_preparation.LocalBinding(uuid4(), uuid4())
    document = {
        "engine_binding_id": str(local.engine_binding_id),
        "credential_scope_id": str(local.credential_scope_id),
    }
    local.require_match(document)
    document[changed] = str(uuid4())
    with pytest.raises(RunnerFactError, match="another account or engine"):
        local.require_match(document)
