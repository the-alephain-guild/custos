"""The signed lane starts only with a capability whose runtime is the running one."""

from __future__ import annotations

import argparse
import copy
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import custos.cli._daemon as daemon
from custos.core import runtime_identity
from custos.core.runner_fact import (
    RunnerFactContractError,
    RunnerFactIdentity,
    _canonical_json_bytes,
    _sha256_hex,
)
from custos.core.runtime_admission import (
    LINE_PREFIX,
    Admission,
    AdmissionDecision,
    AdmissionInputs,
)
from custos.core.runtime_identity import (
    RUNTIME_IMAGE_DIGEST_ENV,
    RuntimeIdentityError,
    capability_contract_digest,
)

ROOT = Path(__file__).resolve().parents[1]
CAPABILITY_RECEIPT_PATH = ROOT / "docs/authority/runner-fact-capability-receipt-golden-v1.json"
PRIVATE_KEY_BYTES = bytes(range(1, 33))
ENGINE_VERSION = "2.0.0rc5+sodex.2"
IMAGE_DIGEST = "sha256:" + "a" * 64
SOURCE_REVISION = "b" * 40


class ReachedFactOutbox(Exception):
    """The startup passed every capability check and went on to open the outbox."""


def image_runtime(**changes: object) -> dict[str, object]:
    return {
        "distribution": "oci_image",
        "image_digest": IMAGE_DIGEST,
        "source_revision": SOURCE_REVISION,
        "engine": "nautilus",
        "engine_version": ENGINE_VERSION,
        **changes,
    }


def development_runtime(**changes: object) -> dict[str, object]:
    return {
        "distribution": "development",
        "image_digest": None,
        "source_revision": None,
        "engine": "nautilus",
        "engine_version": ENGINE_VERSION,
        **changes,
    }


@pytest.fixture
def startup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Run a start up to its outbox, and hold what it decided about live."""
    import custos.core.runtime_admission as admission

    revision = tmp_path / "source-revision"
    revision.write_text(SOURCE_REVISION + "\n")
    monkeypatch.setattr(admission, "RUNTIME_SOURCE_REVISION_FILE", revision)
    monkeypatch.setattr(runtime_identity, "installed_engine_version", lambda: ENGINE_VERSION)
    monkeypatch.delenv(RUNTIME_IMAGE_DIGEST_ENV, raising=False)

    golden = json.loads(CAPABILITY_RECEIPT_PATH.read_text(encoding="utf-8"))
    identity = RunnerFactIdentity.from_private_bytes(PRIVATE_KEY_BYTES, golden["key_id"])
    credential = SimpleNamespace(
        private_key_bytes=PRIVATE_KEY_BYTES,
        machine_key_id=golden["key_id"],
        assert_binding=lambda metadata: None,
    )
    monkeypatch.setattr(
        daemon,
        "RunnerToml",
        SimpleNamespace(read=lambda path: SimpleNamespace(backend_url="https://crucible.invalid")),
    )
    monkeypatch.setattr(
        daemon, "MachineCredentialVault", lambda path: SimpleNamespace(load=lambda: credential)
    )
    monkeypatch.setattr(
        daemon,
        "MachineCredentialHttpClient",
        lambda url, credential: SimpleNamespace(verify_active=lambda: None),
    )

    def outbox(path: Path) -> None:
        raise ReachedFactOutbox

    monkeypatch.setattr(daemon, "RunnerFactOutbox", outbox)
    assert identity.key_id == golden["key_id"]

    bind = daemon._bind_live_admission

    def held(*arguments: object) -> object:
        run.live = bind(*arguments)
        return run.live

    monkeypatch.setattr(daemon, "_bind_live_admission", held)

    def run(
        runtime: object, *, contract: str | None = None, admitted: bool = False, modes=("sandbox",)
    ) -> None:
        document = copy.deepcopy(golden)
        manifest = document["capability_manifest"]
        if runtime is None:
            manifest.pop("runtime", None)
        else:
            manifest["runtime"] = runtime
        document["manifest_digest"] = _sha256_hex(_canonical_json_bytes(manifest))
        receipt = tmp_path / "runner-capability.json"
        receipt.write_text(json.dumps(document), encoding="utf-8")
        decision = AdmissionDecision(
            "accepted",
            None,
            "none",
            datetime.now(UTC),
            candidate_digest=IMAGE_DIGEST,
            source_revision=SOURCE_REVISION,
            contract_digest=contract or capability_contract_digest(manifest),
        )
        args = argparse.Namespace(
            ready_file=tmp_path / "ready.json",
            runner_toml_path=tmp_path / "runner.toml",
            machine_vault=tmp_path / "vault",
            development_local_nats_url="nats://127.0.0.1:4222",
            enabled_modes=modes,
            tenant_id=document["tenant_id"],
            runner_id=document["runner_id"],
            runner_capability=receipt,
            runner_fact_outbox=tmp_path / "outbox.db",
        )
        if admitted:
            args.runtime_admission = Admission(decision, AdmissionInputs())
        daemon.asyncio.run(daemon.run_daemon(args))

    return run


def test_source_runner_starts_with_its_development_runtime(startup) -> None:
    with pytest.raises(ReachedFactOutbox):
        startup(development_runtime())


def test_image_runner_starts_with_its_image_runtime(startup, monkeypatch) -> None:
    monkeypatch.setenv(RUNTIME_IMAGE_DIGEST_ENV, IMAGE_DIGEST)
    with pytest.raises(ReachedFactOutbox):
        startup(image_runtime())


def test_receipt_without_runtime_refuses_the_signed_lane(startup) -> None:
    with pytest.raises(RunnerFactContractError, match="runtime_identity_missing"):
        startup(None)


@pytest.mark.parametrize(
    ("declared", "field"),
    [
        (image_runtime(image_digest="sha256:" + "c" * 64), "image_digest"),
        (image_runtime(source_revision="c" * 40), "source_revision"),
        (image_runtime(engine_version="2.0.0rc6"), "engine_version"),
        (development_runtime(), "distribution"),
    ],
)
def test_runtime_other_than_the_running_one_refuses_the_signed_lane(
    startup, monkeypatch, declared: dict[str, object], field: str
) -> None:
    monkeypatch.setenv(RUNTIME_IMAGE_DIGEST_ENV, IMAGE_DIGEST)
    with pytest.raises(RuntimeIdentityError, match="runtime_identity_mismatch") as raised:
        startup(declared)
    assert field in str(raised.value)
    assert "publish the capability again" in str(raised.value)


def test_a_start_without_an_admission_keeps_live_closed(startup, capsys) -> None:
    with pytest.raises(ReachedFactOutbox):
        startup(development_runtime())
    assert startup.live.decision.summary() == "absent"
    assert LINE_PREFIX not in capsys.readouterr().err


def test_live_admission_holds_for_the_admitted_image(startup, monkeypatch, capsys) -> None:
    monkeypatch.setenv(RUNTIME_IMAGE_DIGEST_ENV, IMAGE_DIGEST)
    with pytest.raises(ReachedFactOutbox):
        startup(image_runtime(), admitted=True)
    assert startup.live.decision.accepted
    assert LINE_PREFIX not in capsys.readouterr().err


OTHER_IMAGE = "sha256:" + "c" * 64


@pytest.mark.parametrize(
    ("running", "declared", "contract", "code"),
    [
        (
            OTHER_IMAGE,
            image_runtime(image_digest=OTHER_IMAGE),
            None,
            "runtime_identity_not_admitted",
        ),
        (None, development_runtime(), None, "runtime_identity_not_admitted"),
        (IMAGE_DIGEST, image_runtime(), "3" * 64, "target_runtime_mismatch"),
    ],
    ids=["another image", "a development build", "other promises"],
)
def test_a_capability_of_another_runtime_closes_only_live(
    startup, monkeypatch, capsys, running, declared, contract, code
) -> None:
    if running is not None:
        monkeypatch.setenv(RUNTIME_IMAGE_DIGEST_ENV, running)
    with pytest.raises(ReachedFactOutbox):
        startup(declared, contract=contract, admitted=True)
    assert startup.live.decision.summary() == f"refused({code})"
    (line,) = [
        row for row in capsys.readouterr().err.splitlines() if row.startswith(LINE_PREFIX.strip())
    ]
    said = json.loads(line.removeprefix(LINE_PREFIX))
    assert (said["stage"], said["outcome"]) == ("binding", "refused")
    assert (said["reason_code"], said["reason_class"]) == (code, "invalid")


def test_an_admission_does_not_excuse_a_runtime_other_than_the_running_one(
    startup, monkeypatch
) -> None:
    monkeypatch.setenv(RUNTIME_IMAGE_DIGEST_ENV, OTHER_IMAGE)
    with pytest.raises(RuntimeIdentityError, match="runtime_identity_mismatch"):
        startup(image_runtime(), admitted=True)


@pytest.mark.parametrize("modes", [("live",), ("testnet", "live")])
def test_live_daemon_refuses_a_paper_identity_before_opening_transport(startup, monkeypatch, modes):
    from unittest.mock import Mock

    client = Mock()
    client.verify_active.side_effect = daemon.MachineCredentialError("paper machine")
    monkeypatch.setattr(daemon, "MachineCredentialHttpClient", lambda *_: client)
    with pytest.raises(daemon.MachineCredentialError, match="paper machine"):
        startup(image_runtime(), modes=modes)
    client.verify_active.assert_called_once_with(require_live=True)


async def test_live_machine_watch_stops_on_explicit_permission_loss(monkeypatch):
    import asyncio
    from unittest.mock import Mock

    client = Mock()
    client.verify_active.side_effect = daemon.MachineCredentialError("no longer live")
    monkeypatch.setattr(daemon, "MachineCredentialHttpClient", lambda *_: client)
    stop = asyncio.Event()
    await asyncio.wait_for(
        daemon._watch_machine_authority(
            stop,
            backend_url="https://control.invalid",
            machine_credential=SimpleNamespace(assert_active=Mock()),
            require_live=True,
            local_check_secs=0.01,
            remote_check_secs=0.01,
        ),
        timeout=2,
    )
    assert stop.is_set()
    client.verify_active.assert_called_once_with(require_live=True)


@pytest.mark.parametrize("local_expiry", [False, True])
async def test_outage_does_not_mask_revocation_or_local_expiry(monkeypatch, local_expiry):
    import asyncio
    from unittest.mock import Mock, call

    client = Mock()
    client.verify_active.side_effect = [
        daemon.MachineCredentialTransportError("offline"),
        None,
        daemon.MachineCredentialRejectedError("revoked"),
    ]
    credential = SimpleNamespace(assert_active=Mock())
    if local_expiry:
        credential.assert_active.side_effect = [None, daemon.MachineCredentialError("expired")]
    monkeypatch.setattr(daemon, "MachineCredentialHttpClient", lambda *_: client)
    stop = asyncio.Event()
    await asyncio.wait_for(
        daemon._watch_machine_authority(
            stop,
            backend_url="https://control.invalid",
            machine_credential=credential,
            require_live=True,
            local_check_secs=0.01,
            remote_check_secs=0.01,
        ),
        timeout=2,
    )
    assert stop.is_set()
    assert credential.assert_active.call_count == (2 if local_expiry else 3)
    assert client.verify_active.call_args_list == [call(require_live=True)] * (
        1 if local_expiry else 3
    )
