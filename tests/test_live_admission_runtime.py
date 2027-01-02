"""Where the runner asks for the admission, from a signed live command to the signed fact.

Real store, real lifecycle and real coordinator, and an admission with real signatures. The
engine is a stand-in with one node. Its key reading and its deploy are recorded, because a
refusal has to come before both.

What stops and what goes on:

- a deployment that runs is never stopped, whatever happens to its admission;
- a restart after a crash is stopped only by a revocation;
- every other start, also the recovery after a restart of the runner, needs all of it.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from custos.artifacts.runtime import ArtifactRuntimeCapabilityV1
from custos.cli._daemon import _sign_admission_event
from custos.contracts.deployment import canonical_deployment_spec_digest
from custos.core.engine_lifecycle import (
    EngineLifecycleConfig,
    EngineLifecycleSupervisor,
    LiveAdmissionRefused,
)
from custos.core.engine_protocol import EngineLifecycleAuthority
from custos.core.live_admission import LiveAdmission, not_admitted
from custos.core.runner_command_intake import CrucibleRunnerCommandAuthenticator
from custos.core.runner_command_runtime import RunnerCommandRuntimeStatus
from custos.core.runner_fact import RunnerFactEmitter
from custos.core.runtime_log_fact import RunnerRuntimeLogEmitter, RuntimeLogRedactor
from tests import test_runner_fact_store as store_fixture
from tests import test_runner_replacement_failure_modes as replacement
from tests.fixtures.toolkit_identity import running
from tests.live_admission_fixture import Host, running_image
from tests.signed_file_fixture import Authority
from tests.test_runner_command_runtime import _ArtifactRuntime
from tests.test_runner_replacement_failure_modes import _no_sleep, _NodeEngine, _Scenario


def live_command(*, mutate_event: Any = None) -> tuple[bytes, str, Any]:
    """The published example command, signed as a live one."""

    def live(event: dict[str, Any]) -> None:
        event["event_plane"]["trading_mode"] = "live"
        payload = event["payload"]
        payload["mode"] = "live"
        spec = payload["deployment_spec"]
        spec["trading_mode"] = "live"
        spec["promotion_id"] = "92000000-0000-4000-8000-000000000012"
        spec["promotion_evidence_digest"] = "c" * 64
        payload["deployment_spec_digest"] = canonical_deployment_spec_digest(spec)
        if mutate_event is not None:
            mutate_event(event)

    raw, subject = store_fixture._signed_command_fixture(mutate_event=live)
    subject = subject.removesuffix("sandbox") + "live"
    raw = _resigned(raw, subject)
    verified = _live_authenticator().verify(subject=subject, signed_envelope_bytes=raw)
    return raw, subject, verified


def _live_authenticator() -> CrucibleRunnerCommandAuthenticator:
    return CrucibleRunnerCommandAuthenticator(
        expected_tenant_id="acme",
        expected_runner_id=store_fixture.RUNNER_ID,
        allowed_trading_modes=frozenset({"live"}),
        signature_keys={"crucible-command-key-a": store_fixture.COMMAND_SIGNING_KEY.public_key()},
    )


def _resigned(raw: bytes, subject: str) -> bytes:
    import base64

    envelope = json.loads(raw)
    encoded = envelope["event_bytes"]
    event = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    framed = b"".join(
        (
            b"CRUCIBLE-DOMAIN-EVENT-V1\0",
            len(subject).to_bytes(4, "big"),
            subject.encode(),
            len(event).to_bytes(8, "big"),
            event,
        )
    )
    envelope["signature"] = store_fixture._encode_base64url(
        store_fixture.COMMAND_SIGNING_KEY.sign(framed)
    )
    return store_fixture._compact_json(envelope)


@pytest.fixture(scope="module")
def authority() -> Authority:
    return Authority()


class Engine(_NodeEngine):
    """A node that ends once for each crash."""

    async def wait_terminal(self, authority: Any) -> Any:
        ended = await super().wait_terminal(authority)
        self.terminal.clear()
        return ended


class Live(_Scenario):
    """A live deployment under an admission, in one process or after a restart of it."""

    def __init__(self, root: Path, host: Host) -> None:
        self.host, self.now = host, host.now
        self.entries: list[str] = []
        self.keys_read = 0
        self.events: list[tuple[str, dict[str, Any]]] = []
        key = {"api_key": replacement.KEY_A, "permission_scope": "trade_no_withdraw"}
        super().__init__(root, old_credential=key, new_credential=key)
        self.renew(admission=self._admission())

    def _admission(self) -> LiveAdmission:
        admission = LiveAdmission(
            self.host.admit(),
            state_root=self.host.state_root,
            clock=lambda: self.now,
            pause=lambda _seconds: None,
        )
        return admission

    def renew(self, *, admission: LiveAdmission) -> None:
        """A new process on the same store: a new engine and a new decision."""
        self.engine = Engine()
        self.admission = admission
        plain = admission.refusal

        async def refusal(*, entry: Any, verified: Any) -> str | None:
            self.entries.append(entry)
            return await plain(entry=entry, verified=verified)

        admission.refusal = refusal  # type: ignore[method-assign]

        def sign(_level: str, event: str, fields: Any, _verified: Any) -> bool:
            self.events.append((event, dict(fields)))
            return True

        admission.alarms.sign = sign
        self.supervisor = EngineLifecycleSupervisor(
            engine=self.engine,
            state_store=self.store,
            artifact_capability=ArtifactRuntimeCapabilityV1.production_ready(),
            config=EngineLifecycleConfig(
                readiness_timeout_secs=1,
                restart_budget=2,
                restart_backoff_initial_secs=0.001,
                restart_backoff_max_secs=0.001,
            ),
            sleep=_no_sleep,
            live_admission=admission,
        )

        async def reading(authority: Any, runtime_spec: Any, credential: Any) -> None:
            self.keys_read += 1

        self.supervisor._require_venue_credential_restrictions = reading
        self.restarts: list[str] = []
        record = self.supervisor._record_restart

        async def recorded(**fields: Any) -> int:
            self.restarts.append(fields["reason_code"])
            return await record(**fields)

        self.supervisor._record_restart = recorded  # type: ignore[method-assign]

    def _coordinator(self, verified: Any) -> Any:
        coordinator = super()._coordinator(verified)
        coordinator._runtime_toolkit_identity = running()
        if verified.command.generation == 1:
            coordinator._artifact_runtime = _ArtifactRuntime()
        return coordinator

    async def run_first(self) -> None:
        """The first command runs and is supervised, and no newer one is recorded."""
        await self.record_first_generation_only()
        self.spec = self.first.command.to_runtime_spec().model_dump(mode="python")
        self.artifact = SimpleNamespace(activation_id="activation-1", strategy=object())
        await self.supervisor.apply(
            delivery_id="delivery-gen1",
            verified=self.first,
            runtime_spec=self.spec,
            credential=dict(self.old_credential),
            artifact=self.artifact,
        )
        self.coordinator._start_engine_supervision(
            delivery_id="delivery-gen1",
            verified=self.first,
            runtime_spec=self.spec,
            credential=dict(self.old_credential),
            artifact=self.artifact,
            artifact_policy_id=None,
        )
        await asyncio.sleep(0)
        self.engine.events.clear()

    async def restart_runner(self, admission: LiveAdmission | None = None) -> None:
        self.keys_read, self.entries, self.events = 0, [], []
        self.renew(admission=admission or self._admission())
        self.coordinator = self._coordinator(self.first)

    async def recover(self) -> None:
        self.coordinator.schedule_recovery(self.first)
        await self.coordinator.recoveries_settled()

    def row(self) -> dict[str, Any]:
        with sqlite3.connect(self.database) as connection:
            connection.row_factory = sqlite3.Row
            found = connection.execute(
                "SELECT desired_status, quarantine_reason FROM desired_deployments"
            ).fetchone()
        return dict(found)

    async def crash(self) -> None:
        """End the node, and wait for what the supervision makes of it."""
        instance = self.first.command.deployment_instance_id
        task = self.coordinator._engine_supervisions[instance]
        self.engine.crash(EngineLifecycleAuthority.from_verified_command(self.first))
        for _ in range(200):
            await asyncio.sleep(0.005)
            if task.done() or "deploy" in self.engine.events:
                break

    async def finish(self) -> None:
        for task in tuple(self.coordinator._engine_supervisions.values()):
            task.cancel()
        await self.close()


@pytest.fixture
def live(tmp_path: Path, authority: Authority, monkeypatch: pytest.MonkeyPatch) -> Live:
    monkeypatch.setattr(replacement, "_verified_command", live_command)
    running_image(monkeypatch, tmp_path)
    return Live(tmp_path, Host(tmp_path / "host", authority))


def expire(live: Live) -> str:
    live.now += timedelta(days=28)
    return "promotion_receipt_expired"


def lose_list(live: Live) -> str:
    live.host.inputs.revocation_list.unlink()
    return "input_missing_revocation_list"


def revoke(live: Live) -> str:
    live.host.publish(11, "candidate_digest")
    return "revoked_candidate_digest"


CHANGES = [expire, lose_list, revoke]
changes = pytest.mark.parametrize("change", CHANGES, ids=[row.__name__ for row in CHANGES])


# A first start


@pytest.mark.asyncio
async def test_an_admitted_live_command_starts(live: Live) -> None:
    await live.record_first_generation_only()
    result, delivery = await live.deliver_once(1)
    assert result.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
    assert live.entries == ["delivery"]
    assert (live.engine.events, live.keys_read) == (["deploy"], 1)
    await live.finish()


@pytest.mark.asyncio
@changes
async def test_a_live_command_is_refused_before_the_key_is_read(live: Live, change: Any) -> None:
    await live.record_first_generation_only()
    code = change(live)
    result, delivery = await live.deliver_once(1)
    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert result.reason_code == f"live_admission_refused:{code}"
    assert delivery.events[-1] == "term"
    assert (live.engine.events, live.keys_read) == ([], 0)
    assert live.events == [
        ("live_admission_gate_refused", {"entry": "delivery", "reason_code": code})
    ]
    assert live.row()["quarantine_reason"] == f"live_admission_refused:{code}"
    await live.finish()


@pytest.mark.asyncio
async def test_without_an_admission_live_is_refused_and_sandbox_goes_on(
    live: Live, tmp_path: Path, monkeypatch
) -> None:
    await live.record_first_generation_only()
    await live.restart_runner(not_admitted())
    result, _ = await live.deliver_once(1)
    assert result.reason_code == "live_admission_refused:admission_not_accepted"
    await live.finish()

    monkeypatch.setattr(replacement, "_verified_command", store_fixture._verified_command)
    sandbox = _Scenario(tmp_path / "sandbox-store")
    asked: list[str] = []

    class Closed:
        async def refusal(self, **_: Any) -> str:
            asked.append("refusal")
            return "admission_not_accepted"

        async def withdrawn(self, **_: Any) -> str:
            asked.append("withdrawn")
            return "revoked_candidate_digest"

    sandbox.engine.__class__ = Engine  # Ends once, not again right after the restart.
    sandbox.supervisor._live_admission = Closed()  # type: ignore[assignment]
    sandbox.read_answers(None)
    await Live.run_first(sandbox)
    sandbox.engine.crash(EngineLifecycleAuthority.from_verified_command(sandbox.first))
    for _ in range(200):
        await asyncio.sleep(0.005)
        if "deploy" in sandbox.engine.events:
            break
    assert sandbox.engine.events == ["stop", "deploy"]
    assert asked == []
    assert sandbox.supervised_generation == 1
    assert list(sandbox.coordinator.supervised_live_commands()) == []
    for task in tuple(sandbox.coordinator._engine_supervisions.values()):
        task.cancel()
    await sandbox.close()


# While it runs


@pytest.mark.asyncio
@changes
async def test_a_running_deployment_goes_on_when_its_command_comes_again(
    live: Live, change: Any
) -> None:
    await live.run_first()
    change(live)
    live.entries.clear()
    receipt = await live.supervisor.apply(
        delivery_id="again",
        verified=live.first,
        runtime_spec=live.spec,
        credential=live.old_credential,
        artifact=live.artifact,
    )
    assert receipt.checks.ready
    assert (live.engine.events, live.entries, live.events) == ([], [], [])
    assert live.engine.running and live.supervised_generation == 1
    await live.finish()


@pytest.mark.asyncio
@changes
async def test_the_regular_check_stops_nothing(live: Live, change: Any) -> None:
    await live.run_first()
    change(live)
    await live.admission.check()
    assert live.engine.events == []
    assert live.engine.running and live.supervised_generation == 1
    said = {event for event, _ in live.events}
    assert "runtime_admission_mounted_refused" in said
    assert ("runtime_admission_revoked" in said) is (change is revoke)
    await live.finish()


@pytest.mark.asyncio
async def test_a_record_that_says_ready_is_no_running_engine(live: Live) -> None:
    """After a restart of the runner the store still says ready, and nothing runs."""
    await live.run_first()
    live.engine.running = False
    expire(live)
    with pytest.raises(LiveAdmissionRefused, match="promotion_receipt_expired"):
        await live.supervisor.apply(
            delivery_id="again",
            verified=live.first,
            runtime_spec=live.spec,
            credential=live.old_credential,
            artifact=live.artifact,
        )
    # The refusal costs no restart of the budget, and touches nothing.
    assert live.restarts == []
    assert (live.engine.events, live.keys_read) == ([], 1)
    await live.finish()


# A newer command


@pytest.mark.asyncio
async def test_a_refused_newer_command_stops_the_older_one_before_it_is_signed(
    live: Live,
) -> None:
    await live.start_first_generation()
    live.running_at_signing.clear()
    expire(live)
    result = await live.deliver()
    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert result.reason_code == "live_admission_refused:promotion_receipt_expired"
    assert live.engine.events == ["stop"]
    assert live.running_at_signing == [False]
    assert live.second_generation_facts() == [("retry_exhausted", "stopped")]
    assert live.supervised_generation is None
    assert live.events[0][0] == "live_admission_gate_refused"
    await live.finish()


@pytest.mark.asyncio
async def test_a_refusal_is_not_signed_over_an_engine_that_does_not_stop(live: Live) -> None:
    await live.start_first_generation()
    live.running_at_signing.clear()
    expire(live)
    live.engine.failing_stops = 1
    result, _ = await live.deliver_once(1)
    assert result.status is not RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert live.running_at_signing == []
    assert live.engine.running
    await live.finish()


@pytest.mark.asyncio
async def test_an_admitted_newer_command_replaces_the_older_one(live: Live) -> None:
    await live.start_first_generation()
    result = await live.deliver()
    assert result.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
    assert live.engine.events == ["stop", "deploy"]
    assert live.supervised_generation == 2
    await live.finish()


# After a restart of the runner


def _material_client(live: Live) -> Any:
    from datetime import UTC, datetime
    from uuid import uuid4

    from custos.core.machine_credential_vault import MachineCredential, generate_machine_identity
    from custos.core.runner_material_authority import RunnerMaterialAuthorityClient

    command = live.first.command
    private, key_id = generate_machine_identity()
    machine = MachineCredential(
        tenant_id=command.tenant_id,
        runner_id=command.runner_id,
        credential_id=uuid4(),
        credential_version=1,
        credential_valid_until=datetime.now(UTC) + timedelta(hours=1),
        machine_key_id=key_id,
        machine_credential="rkc1.local-recovery-fixture",
        private_key_bytes=private.private_bytes_raw(),
    )
    return RunnerMaterialAuthorityClient("https://authority.invalid", machine)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 409], ids=["superseded", "withdrawn"])
async def test_recovery_rechecks_the_kept_live_command_before_using_keys(
    live: Live, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """No new delivery tells the restarted runner that the old start has lost authority."""
    from io import BytesIO
    from urllib.error import HTTPError

    from custos.artifacts.release_resolver import CrucibleStrategyReleaseArtifactResolverV1

    await live.run_first()
    command = live.first.command
    requests: list[dict[str, Any]] = []

    def refuse(request: Any, **kwargs: Any) -> None:
        assert request.selector == "/api/v1/runner-material/resolve"
        requests.append(json.loads(request.data))
        raise HTTPError(request.full_url, status, "refused", {}, BytesIO(b"{}"))

    monkeypatch.setattr("urllib.request.build_opener", lambda *_: SimpleNamespace(open=refuse))
    live.release_resolver = CrucibleStrategyReleaseArtifactResolverV1(
        authority=_material_client(live),
        materializer=SimpleNamespace(),
    )
    await live.restart_runner()
    await live.recover()
    [sent] = requests
    assert sent["deployment_instance_id"] == str(command.deployment_instance_id)
    assert sent["generation"] == 1
    assert sent["command_fingerprint"] == live.first.command_fingerprint
    assert (live.engine.events, live.keys_read) == ([], 0)
    assert live.supervised_generation is None
    assert live.row() == {
        "desired_status": "quarantined",
        "quarantine_reason": "artifact_authority_rejected:strategyreleaseresolutionrejected",
    }
    await live.finish()


@pytest.mark.asyncio
async def test_an_admitted_deployment_is_recovered(live: Live) -> None:
    await live.run_first()
    await live.restart_runner()
    await live.recover()
    assert live.entries == ["startup_recovery"]
    assert "deploy" in live.engine.events and live.keys_read == 1
    assert live.supervised_generation == 1
    assert live.events == []
    await live.finish()


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before the start", "after the start"])
@changes
async def test_a_recovery_needs_the_whole_admission(live: Live, change: Any, when: str) -> None:
    await live.run_first()
    if when == "before the start":
        live.host.now += timedelta(days=28) if change is expire else timedelta()
        code = change(live)
        await live.restart_runner()
        assert live.admission.decision.reason_code == code
        code = "admission_not_accepted"
    else:
        await live.restart_runner()
        code = change(live)
    await live.recover()
    # Once: a refusal for good is not tried again.
    assert live.entries == ["startup_recovery"]
    assert (live.engine.events, live.keys_read) == ([], 0)
    assert live.supervised_generation is None
    assert live.events == [
        ("live_admission_gate_refused", {"entry": "startup_recovery", "reason_code": code})
    ]
    assert live.row() == {
        "desired_status": "quarantined",
        "quarantine_reason": f"live_admission_refused:{code}",
    }
    assert live.facts_for(1)[-1] == ("retry_exhausted", "stopped")
    assert await live.store.list_recoverable_desired_command_identities() == ()
    await live.finish()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [None, expire], ids=["admitted", "expired"])
async def test_a_command_that_never_ran_is_a_new_start_after_a_restart(
    live: Live, change: Any
) -> None:
    await live.record_first_generation_only()
    if change is not None:
        change(live)
    await live.restart_runner()
    await live.recover()
    assert live.entries == ["startup_recovery"]
    assert live.engine.events == ([] if change else ["deploy"])
    assert live.row()["quarantine_reason"] == (
        "live_admission_refused:promotion_receipt_expired" if change else None
    )
    await live.finish()


# After a crash inside the runner


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply,blocked",
    [
        ("runner_command_superseded", True),
        ("runner_account_withdrawn", True),
        ("runner_material_conflict", False),
        ("wrong_request", False),
        ("retryable", False),
        ("duplicate", False),
        ("gateway", False),
        ("offline", False),
    ],
)
async def test_crash_rechecks_the_command_even_without_a_new_delivery(
    live: Live, monkeypatch: pytest.MonkeyPatch, reply: str, blocked: bool
) -> None:
    from io import BytesIO
    from urllib.error import HTTPError, URLError

    await live.run_first()
    live.supervisor._restart_refusal = _material_client(live).restart_refusal
    requests: list[dict[str, Any]] = []

    def respond(request: Any, **kwargs: Any) -> None:
        sent = json.loads(request.data)
        requests.append(sent)
        if reply == "offline":
            raise URLError("offline")
        document = {
            "code": reply if reply.startswith("runner_") else "runner_command_superseded",
            "correlation_id": "other" if reply == "wrong_request" else sent["correlation_id"],
            "message": "refused",
            "retryable": reply == "retryable",
        }
        raw = json.dumps(document)
        if reply == "duplicate":
            raw = '{"retryable":true,' + raw[1:]
        status = 404 if reply == "gateway" else 409
        raise HTTPError(request.full_url, status, "refused", {}, BytesIO(raw.encode()))

    monkeypatch.setattr("urllib.request.build_opener", lambda *_: SimpleNamespace(open=respond))
    await live.crash()
    assert live.engine.events == (["stop"] if blocked else ["stop", "deploy"])
    [sent] = requests
    assert sent["command_fingerprint"] == live.first.command_fingerprint
    assert sent["generation"] == 1
    assert live.row()["quarantine_reason"] == (reply if blocked else None)
    if blocked:
        assert live.facts_for(1)[-1] == ("retry_exhausted", "stopped")
        assert await live.store.list_recoverable_desired_command_identities() == ()
    await live.finish()


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [None, "runner_account_withdrawn"])
async def test_a_stop_recorded_during_the_remote_check_wins(live: Live, answer: str | None) -> None:
    await live.run_first()

    def stop(event: dict[str, Any]) -> None:
        replacement._next_generation(event)
        event["payload"]["lifecycle_state"] = "stopped"

    _, _, newer = live_command(mutate_event=stop)

    async def during_read(verified: Any) -> str | None:
        await live.store.record_desired_command(
            command=newer.command,
            command_fingerprint=newer.command_fingerprint,
            verification_receipt=newer.verification_receipt,
        )
        return answer

    before = live.facts_for(1)
    live.supervisor._restart_refusal = during_read
    await live.crash()
    assert live.engine.events == ["stop"]
    assert live.facts_for(1) == before
    assert live.row()["desired_status"] != "quarantined"
    await live.finish()


@pytest.mark.asyncio
async def test_the_next_deploy_attempt_sees_a_later_withdrawal(live: Live) -> None:
    await live.run_first()
    decisions = iter([None, "runner_account_withdrawn"])
    attempts = []

    async def recheck(verified: Any) -> str | None:
        return next(decisions)

    async def fail(*args: Any) -> None:
        attempts.append(1)
        raise RuntimeError("first restart failed")

    live.engine.deploy = fail
    live.supervisor._restart_refusal = recheck
    await live.crash()
    assert attempts == [1]
    assert live.row()["quarantine_reason"] == "runner_account_withdrawn"
    await live.finish()


@pytest.mark.asyncio
async def test_a_revoked_deployment_stays_down_after_a_crash(live: Live) -> None:
    await live.run_first()
    code = revoke(live)
    live.keys_read = 0
    await live.crash()
    assert live.engine.events == ["stop"]
    assert live.keys_read == 0
    # The crash itself is the only restart counted.
    assert live.restarts == ["zombie_disconnect"]
    assert live.row()["quarantine_reason"] == f"live_admission_refused:{code}"
    assert ("live_admission_gate_refused") in [event for event, _ in live.events]
    # No failure is queued, so the runner and its other deployments go on.
    await live.finish()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [expire, lose_list], ids=["expire", "lose_list"])
async def test_anything_less_than_a_revocation_lets_it_come_back(live: Live, change: Any) -> None:
    await live.run_first()
    change(live)
    live.keys_read = 0
    await live.crash()
    assert live.engine.events == ["stop", "deploy"]
    assert live.keys_read == 1
    assert live.engine.running
    said = [event for event, _ in live.events]
    assert ("runtime_revocation_check_unavailable" in said) is (change is lose_list)
    await live.finish()


@pytest.mark.asyncio
async def test_a_newer_command_ends_the_restart_before_the_check(live: Live) -> None:
    from custos.core.runner_fact import RunnerStateSupersededError

    await live.run_first()
    asked: list[object] = []

    async def withdrawn(**_: Any) -> None:
        asked.append(1)

    live.admission.withdrawn = withdrawn  # type: ignore[method-assign]
    lease, leases = live.store.record_in_progress_lease, 0

    async def superseded(**fields: Any) -> None:
        nonlocal leases
        leases += 1
        if leases == 2:
            raise RunnerStateSupersededError("a newer command owns the instance")
        await lease(**fields)

    live.store.record_in_progress_lease = superseded
    await live.crash()
    assert asked == []
    assert live.engine.events == ["stop"]
    assert live.row()["desired_status"] != "quarantined"
    await live.finish()


@pytest.mark.integration
@pytest.mark.docker
@pytest.mark.asyncio
async def test_a_lost_live_stop_can_still_be_applied_after_engine_crash(
    live: Live, tmp_path: Path
) -> None:
    """A simulated control owner keeps its signed stop outside the disposable broker."""
    import nats

    from custos.core.runner_command_intake import CommandDeliveryPolicy, CommandIntakeCoordinator
    from custos.core.runner_control_consumer import JetStreamCommandDelivery
    from tests.integration.test_signed_commands_come_back import _broker

    def stop(event: dict[str, Any]) -> None:
        replacement._next_generation(event)
        event["payload"]["lifecycle_state"] = "stopped"

    with _broker(tmp_path) as url:
        control = await nats.connect(url, user="control-plane", password="control-plane")
        try:
            await live.run_first()
            payload, subject, current = live_command(mutate_event=stop)
            js = control.jetstream()
            name = "LIVE_COMMANDS"
            await js.add_stream(name=name, subjects=[subject])
            await js.publish(subject, payload)
            assert (await js.stream_info(name)).state.messages == 1
            await js.delete_stream(name)
            await js.add_stream(name=name, subjects=[subject])
            assert (await js.stream_info(name)).state.messages == 0

            async def check(kept: Any) -> str | None:
                assert kept.command.deployment_instance_id == current.command.deployment_instance_id
                assert current.command.generation > kept.command.generation
                return "runner_command_superseded"

            live.supervisor._restart_refusal = check
            await live.crash()
            assert live.engine.events == ["stop"]
            assert live.row()["quarantine_reason"] == "runner_command_superseded"
            assert live.facts_for(2) == []

            # Reissue the exact bytes. Only the signed stop may settle generation 2.
            live.coordinator._intake = CommandIntakeCoordinator(
                authenticator=_live_authenticator(),
                durability=live.store,
                policy=CommandDeliveryPolicy(),
            )
            subscription = await js.pull_subscribe(subject, durable="recover")
            for expected in (
                RunnerCommandRuntimeStatus.APPLIED_ACKED,
                RunnerCommandRuntimeStatus.INTAKE_HANDLED,
            ):
                await js.publish(subject, payload)
                [message] = await subscription.fetch(1, timeout=3)
                delivery = JetStreamCommandDelivery(message)
                result = await live.coordinator.process(delivery)
                assert result.status == expected, result.reason_code
                assert delivery.settled
                assert live.facts_for(2) == [("applied", "stopped")]
            assert "deploy" not in live.engine.events
        finally:
            await control.close()
            await live.finish()


# What is signed


@pytest.mark.asyncio
@pytest.mark.parametrize("quarantined", [False, True])
async def test_a_refusal_is_signed_as_a_log_fact_also_for_a_quarantined_deployment(
    live: Live, quarantined: bool
) -> None:
    await live.record_first_generation_only()
    if quarantined:
        expire(live)
        await live.deliver_once(1)
        assert live.row()["desired_status"] == "quarantined"
    outbox, _ = store_fixture._runner_fact_store(live.database)
    logs = RunnerRuntimeLogEmitter(
        emitter=RunnerFactEmitter(outbox, live.store._identity, lambda: None),
        capability=SimpleNamespace(binding_status="validated"),  # type: ignore[arg-type]
        redactor=RuntimeLogRedactor(),
    )

    def sign(verified: Any, running_now: tuple[Any, ...] = ()) -> bool:
        return _sign_admission_event(
            logs,
            store_fixture._runner_authority,
            lambda: running_now,
            "error",
            "live_admission_gate_refused",
            {"entry": "delivery", "reason_code": "promotion_receipt_expired"},
            verified,
        )

    assert sign(live.first)
    assert not sign(None)
    assert sign(None, (live.first,))
    with sqlite3.connect(live.database) as connection:
        rows = connection.execute("SELECT payload FROM runner_fact_outbox").fetchall()
    logged = [bytes(row[0]) if isinstance(row[0], bytes) else row[0].encode() for row in rows]
    assert sum(b"live_admission_gate_refused" in row for row in logged) == 2
    await live.finish()


@pytest.mark.asyncio
async def test_only_live_deployments_that_run_carry_a_general_warning(live: Live) -> None:
    await live.run_first()
    assert [row.command.generation for row in live.coordinator.supervised_live_commands()] == [1]
    await live.finish()
