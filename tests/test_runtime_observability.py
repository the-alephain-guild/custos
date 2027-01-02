"""Runtime health is a read-only projection of the sole RunnerFact store."""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from custos.cli._daemon import _collect_runtime_environment_metrics
from custos.cli.subcommands.health import _health
from custos.core.nats_transport import RunnerNatsTransportError
from custos.core.readiness import ReadinessFile, is_ready_file, read_health_file
from custos.core.runner_fact import RunnerFactOutbox


class _TransportCredential:
    def __init__(self, expires_at: datetime) -> None:
        self.expires_at = expires_at


class _TransportProfile:
    def __init__(self, expires_at: datetime, *, active: bool) -> None:
        self.credential = _TransportCredential(expires_at)
        self._active = active

    def assert_active(self) -> None:
        if not self._active:
            raise RunnerNatsTransportError("fixture authority is revoked")


@pytest.mark.asyncio
async def test_runtime_metrics_include_artifact_and_transport_observations(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 7, 26, 12, 0, tzinfo=UTC)
    cache = tmp_path / "cache"
    active = tmp_path / "active"
    quarantine = tmp_path / "quarantine"
    (cache / "sha256").mkdir(parents=True)
    (cache / "sha256" / "artifact").write_bytes(b"cache")
    (active / "release-a").mkdir(parents=True)
    (active / "release-a" / "strategy.whl").write_bytes(b"active")
    (active / "activation-failed-release-b").mkdir()
    (active / "activation-failed-release-b" / "strategy.whl").write_bytes(b"failed")
    (quarantine / "release-c").mkdir(parents=True)
    (quarantine / "release-c" / "strategy.whl").write_bytes(b"quarantine")

    environment = _collect_runtime_environment_metrics(
        artifact_cache_dir=cache,
        artifact_activation_dir=active,
        artifact_quarantine_dir=quarantine,
        transport_profiles={
            "sandbox": _TransportProfile(now + timedelta(minutes=10), active=True),
            "testnet": _TransportProfile(now + timedelta(minutes=20), active=False),
        },  # type: ignore[arg-type]
        now=now,
    )
    metrics = await RunnerFactOutbox(tmp_path / "runner-state.sqlite3").runtime_metrics(
        now=now,
        environment=environment,
    )

    assert metrics.artifact_cache_bytes == len(b"cache")
    assert metrics.artifact_activation_bytes == len(b"active") + len(b"failed")
    assert metrics.active_artifacts == 1
    assert metrics.quarantined_artifacts == 2
    assert metrics.transport_authorities == 2
    assert metrics.invalid_transport_authorities == 1
    assert metrics.next_transport_expiry_seconds == 600


def _insert_desired(
    connection: sqlite3.Connection,
    *,
    instance_id: str,
    fingerprint: str,
    updated_at_ns: int,
) -> None:
    connection.execute(
        """
        INSERT INTO desired_deployments (
            deployment_instance_id, tenant_id, trading_mode, runner_id,
            deployment_spec_id, deployment_spec_digest, generation,
            command_event_id, exact_subject, command_fingerprint,
            verified_event_bytes_digest, signer_key_id, signature_profile,
            verification_receipt, canonical_command, exact_event_bytes,
            desired_status, quarantine_reason, updated_at_ns
        ) VALUES (?, 'tenant-a', 'sandbox', 'runner-a', ?, ?, 1, ?, ?, ?,
                  ?, 'domain-key', 'ed25519.v1', '{}', '{}', X'7B7D',
                  'running', NULL, ?)
        """,
        (
            instance_id,
            f"spec-{instance_id}",
            "a" * 64,
            f"event-{instance_id}",
            "crucible.runner.command.v1.tenant-a.runner-a.sandbox",
            fingerprint,
            "b" * 64,
            updated_at_ns,
        ),
    )


@pytest.mark.asyncio
async def test_runtime_metrics_project_store_health_without_a_second_journal(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 7, 23, 12, 0, tzinfo=UTC)
    now_ns = int(now.timestamp() * 1_000_000_000)
    outbox = RunnerFactOutbox(tmp_path / "runner-state.sqlite3")
    with sqlite3.connect(outbox.path) as connection:
        connection.execute(
            """
            INSERT INTO runner_fact_outbox (
                batch_id, stream_key, subject, source_seq_start, source_seq_end,
                payload, created_at, attempts, last_error
            ) VALUES (?, 'stream-a', 'crucible.runner.fact.v1.tenant-a.runner-a.sandbox',
                      1, 1, X'7B7D', ?, 3, 'NoRespondersError')
            """,
            (
                "00000000-0000-4000-8000-000000000001",
                (now - timedelta(seconds=40)).isoformat(),
            ),
        )
        connection.execute(
            """
            INSERT INTO runner_fact_publication_receipt (
                batch_id, stream_key, subject, source_seq_start, source_seq_end,
                batch_payload_sha256, broker_stream, broker_sequence,
                broker_domain, duplicate, publish_attempts, published_at
            ) VALUES (?, 'stream-b',
                      'crucible.runner.fact.v1.tenant-a.runner-a.sandbox',
                      2, 2, ?, 'CRUCIBLE_RUNNER_FACT_V1', 19,
                      'SIM', 0, 1, ?)
            """,
            (
                "00000000-0000-4000-8000-000000000002",
                "9" * 64,
                (now - timedelta(seconds=3)).isoformat(),
            ),
        )
        _insert_desired(
            connection,
            instance_id="00000000-0000-4000-8000-000000000010",
            fingerprint="c" * 64,
            updated_at_ns=now_ns - 35_000_000_000,
        )
        _insert_desired(
            connection,
            instance_id="00000000-0000-4000-8000-000000000020",
            fingerprint="d" * 64,
            updated_at_ns=now_ns - 20_000_000_000,
        )
        connection.execute(
            """
            INSERT INTO applied_deployments (
                deployment_instance_id, deployment_spec_id, deployment_spec_digest,
                generation, command_fingerprint, engine_handle, observed_status,
                restart_count, quarantine_reason, updated_at_ns
            ) VALUES (?, ?, ?, 1, ?, 'engine-20', 'quarantined', 2,
                      'restart_budget_exhausted', ?)
            """,
            (
                "00000000-0000-4000-8000-000000000020",
                "spec-00000000-0000-4000-8000-000000000020",
                "a" * 64,
                "d" * 64,
                now_ns - 5_000_000_000,
            ),
        )
        connection.execute(
            """
            INSERT INTO command_in_progress_lease (
                deployment_instance_id, delivery_id, generation,
                command_fingerprint, lease_until_ns, restart_count,
                last_reason_code, updated_at_ns
            ) VALUES (?, 'delivery-10', 1, ?, ?, 1, 'engine_starting', ?)
            """,
            (
                "00000000-0000-4000-8000-000000000010",
                "c" * 64,
                now_ns - 1,
                now_ns - 10_000_000_000,
            ),
        )
        connection.execute(
            """
            INSERT INTO command_outcomes (
                outcome_id, delivery_id, tenant_id, trading_mode, runner_id,
                deployment_instance_id, generation, command_fingerprint,
                exact_subject, raw_envelope_digest, outcome, reason_code,
                durable_disposition, lifecycle_batch_id, recorded_at_ns
            ) VALUES ('outcome-1', 'delivery-20', 'tenant-a', 'sandbox', 'runner-a',
                      ?, 1, ?, 'subject', ?, 'quarantined', 'restart_budget',
                      'term', NULL, ?)
            """,
            (
                "00000000-0000-4000-8000-000000000020",
                "d" * 64,
                "e" * 64,
                now_ns - 4_000_000_000,
            ),
        )
        policy_id = "00000000-0000-4000-8000-000000000030"
        connection.execute(
            """
            INSERT INTO runner_cap_policy (
                policy_id, policy_revision, policy_digest, tenant_scope,
                trading_mode, runner_id, settlement_currency, max_order_notional,
                max_notional, effective_at_ns, expires_at_ns, policy_status,
                signer_key_id, signature_profile, exact_subject, fingerprint,
                verified_event_bytes_digest, exact_event_bytes, signed_policy,
                policy_json, consumed_at_ns
            ) VALUES (?, 1, ?, 'tenant-a', 'sandbox', 'runner-a', 'USDT',
                      '10', '100', ?, ?, 'active', 'domain-key', 'ed25519.v1',
                      'policy.subject', ?, ?, X'7B7D', X'7B7D', '{}', ?)
            """,
            (
                policy_id,
                "f" * 64,
                now_ns - 60_000_000_000,
                now_ns - 5_000_000_000,
                "1" * 64,
                "2" * 64,
                now_ns - 60_000_000_000,
            ),
        )
        connection.execute(
            """
            INSERT INTO runner_cap_policy_head (
                tenant_scope, trading_mode, runner_id, policy_id,
                policy_revision, policy_digest, updated_at_ns
            ) VALUES ('tenant-a', 'sandbox', 'runner-a', ?, 1, ?, ?)
            """,
            (policy_id, "f" * 64, now_ns - 60_000_000_000),
        )

    metrics = await outbox.runtime_metrics(now=now)

    assert metrics.sqlite_quick_check == "ok"
    assert metrics.pending_fact_batches == 1
    assert metrics.oldest_pending_fact_age_seconds == 40
    assert metrics.fact_publish_attempts == 3
    assert metrics.published_fact_batches == 1
    assert metrics.last_fact_puback_age_seconds == 3
    assert metrics.desired_deployments == 2
    assert metrics.desired_applied_drift == 1
    assert metrics.oldest_desired_applied_drift_age_seconds == 35
    assert metrics.quarantined_deployments == 1
    assert metrics.restart_count_total == 2
    assert metrics.in_progress_commands == 1
    assert metrics.overdue_in_progress_commands == 1
    assert metrics.command_outcomes == 1
    assert metrics.terminal_command_outcomes == 1
    assert metrics.last_command_outcome_age_seconds == 4
    assert metrics.policy_heads == 1
    assert metrics.expired_policy_heads == 1
    assert metrics.next_policy_expiry_seconds == -5
    assert metrics.artifact_cache_bytes == 0
    assert metrics.artifact_activation_bytes == 0
    assert metrics.active_artifacts == 0
    assert metrics.quarantined_artifacts == 0
    assert metrics.transport_authorities == 0
    assert metrics.invalid_transport_authorities == 0
    assert metrics.next_transport_expiry_seconds is None
    assert metrics.database_bytes > 0
    assert metrics.disk_free_bytes > 0


@pytest.mark.asyncio
async def test_readiness_json_exposes_exact_mode_and_runtime_health(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ready_path = tmp_path / "runner-ready.json"
    metrics = await RunnerFactOutbox(tmp_path / "runner-state.sqlite3").runtime_metrics()
    readiness = ReadinessFile(
        ready_path,
        tenant_id="tenant-a",
        runner_id="runner-a",
        credential_id="00000000-0000-4000-8000-000000000001",
        credential_version=1,
        credential_valid_until="2099-01-01T00:00:00Z",
        machine_key_id="machine-key-a",
    )
    readiness.mark_ready(
        strategy_id=None,
        nats_connected=True,
        deployment_subscription=True,
        transport_modes={"sandbox": True},
        runtime_metrics=metrics.to_dict(),
    )

    assert is_ready_file(ready_path)
    assert read_health_file(ready_path) is not None
    assert _health(argparse.Namespace(ready_file=ready_path, json=True)) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["transport_modes"] == {"sandbox": True}
    assert output["runtime_metrics"]["schema_version"] == (
        "alephain.custos.runner-runtime-metrics.v1"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("admission", ["absent", "refused(promotion_receipt_expired)", "accepted"])
@pytest.mark.parametrize("modes", [("live",), ("live", "sandbox"), ("sandbox",)])
async def test_only_a_runner_for_live_alone_is_unready_while_live_is_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], admission: str, modes: tuple[str, ...]
) -> None:
    ready_path = tmp_path / "runner-ready.json"
    metrics = await RunnerFactOutbox(tmp_path / "runner-state.sqlite3").runtime_metrics()
    readiness = ReadinessFile(
        ready_path,
        tenant_id="tenant-a",
        runner_id="runner-a",
        credential_id="00000000-0000-4000-8000-000000000001",
        credential_version=1,
        credential_valid_until="2099-01-01T00:00:00Z",
        machine_key_id="machine-key-a",
    )
    readiness.mark_ready(
        strategy_id=None,
        nats_connected=True,
        deployment_subscription=True,
        transport_modes={mode: True for mode in modes},
        runtime_metrics=metrics.to_dict(),
        live_admission=admission,
        promotion_expires_at="2026-12-31T00:00:00Z",
        runtime_admission={"candidate_digest": "sha256:" + "a" * 64},
    )

    ready = modes != ("live",) or admission == "accepted"
    assert _health(argparse.Namespace(ready_file=ready_path, json=True)) == (0 if ready else 1)
    output = json.loads(capsys.readouterr().out)
    assert output["ready"] is ready
    assert output["live_admission"] == admission
    assert output["promotion_expires_at"] == "2026-12-31T00:00:00Z"
    assert output["runtime_admission"] == {"candidate_digest": "sha256:" + "a" * 64}

    # Decided again by the reader, and a file of an earlier runner is not read at all.
    ready_path.write_text(json.dumps({**output, "ready": True}))
    assert is_ready_file(ready_path) is ready
    for field in ("live_admission", "promotion_expires_at", "runtime_admission"):
        ready_path.write_text(json.dumps({k: v for k, v in output.items() if k != field}))
        assert read_health_file(ready_path) is None


def test_readiness_rejects_a_hidden_failed_transport_mode(tmp_path: Path) -> None:
    ready_path = tmp_path / "runner-ready.json"
    readiness = ReadinessFile(
        ready_path,
        tenant_id="tenant-a",
        runner_id="runner-a",
        credential_id="00000000-0000-4000-8000-000000000001",
        credential_version=1,
        credential_valid_until="2099-01-01T00:00:00Z",
        machine_key_id="machine-key-a",
    )
    runtime_metrics = {
        "schema_version": "alephain.custos.runner-runtime-metrics.v1",
        "collected_at": "2026-07-23T12:00:00Z",
        "database_bytes": 1,
        "wal_bytes": 0,
        "disk_free_bytes": 1,
        "sqlite_quick_check": "ok",
        "pending_fact_batches": 0,
        "oldest_pending_fact_age_seconds": None,
        "fact_publish_attempts": 0,
        "published_fact_batches": 0,
        "last_fact_puback_age_seconds": None,
        "desired_deployments": 0,
        "desired_applied_drift": 0,
        "oldest_desired_applied_drift_age_seconds": None,
        "quarantined_deployments": 0,
        "restart_count_total": 0,
        "in_progress_commands": 0,
        "overdue_in_progress_commands": 0,
        "command_outcomes": 0,
        "terminal_command_outcomes": 0,
        "last_command_outcome_age_seconds": None,
        "policy_heads": 0,
        "expired_policy_heads": 0,
        "next_policy_expiry_seconds": None,
        "artifact_cache_bytes": 0,
        "artifact_activation_bytes": 0,
        "active_artifacts": 0,
        "quarantined_artifacts": 0,
        "transport_authorities": 0,
        "invalid_transport_authorities": 0,
        "next_transport_expiry_seconds": None,
    }
    readiness.mark_ready(
        strategy_id=None,
        nats_connected=True,
        deployment_subscription=True,
        transport_modes={"sandbox": True, "live": False},
        runtime_metrics=runtime_metrics,
    )

    assert not is_ready_file(ready_path)
    state = read_health_file(ready_path)
    assert state is not None
    assert state["ready"] is False
    assert _health(argparse.Namespace(ready_file=ready_path, json=True)) == 1


@pytest.mark.asyncio
async def test_command_loss_and_live_admission_are_independent_readiness_gates(tmp_path: Path):
    ready = tmp_path / "ready.json"
    metrics = await RunnerFactOutbox(tmp_path / "runner.sqlite3").runtime_metrics()
    file = ReadinessFile(
        ready,
        "tenant-a",
        "runner-a",
        "00000000-0000-4000-8000-000000000001",
        1,
        "2099-01-01T00:00:00Z",
        "machine-key-a",
    )
    unheard = {
        "unheard_since": "2020-01-01T00:00:00Z",
        "unhealthy_from": "2020-01-01T00:03:00Z",
        "reason": "consumer unavailable",
    }
    heard = dict.fromkeys(unheard)
    for admission, commands, expected in (
        ("accepted", heard, True),
        ("accepted", unheard, False),
        ("refused(runtime_revoked)", heard, False),
        ("accepted", heard, True),
    ):
        file.mark_ready(
            strategy_id=None,
            nats_connected=True,
            deployment_subscription=commands is heard,
            transport_modes={"live": True},
            runtime_metrics=metrics.to_dict(),
            live_admission=admission,
            commands=commands,
        )
        record = read_health_file(ready)
        assert record["ready"] is expected
        assert record["commands"] == commands
        ready.write_text(json.dumps({**record, "ready": True}))
        assert is_ready_file(ready) is expected
    ready.write_text(json.dumps({**record, "commands": {**heard, "reason": "unknown"}}))
    assert read_health_file(ready) is None


def _publish_until_killed(ready_path: Path, metrics: dict, pipe) -> None:
    publisher = ReadinessFile(
        ready_path,
        "tenant-a",
        "runner-a",
        "00000000-0000-4000-8000-000000000001",
        1,
        "2099-01-01T00:00:00Z",
        "machine-key-a",
    )
    for _ in range(2):
        publisher.mark_ready(
            strategy_id=None,
            nats_connected=True,
            deployment_subscription=True,
            transport_modes={"live": True},
            runtime_metrics=metrics,
            live_admission="accepted",
        )
        pipe.send("ready")
        pipe.recv()


@pytest.mark.asyncio
async def test_live_health_does_not_survive_a_crashed_publisher(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import multiprocessing

    path = tmp_path / "runner-ready.json"
    metrics = await RunnerFactOutbox(tmp_path / "runner.sqlite3").runtime_metrics()
    context = multiprocessing.get_context("spawn")
    reader, child = context.Pipe()
    daemon = context.Process(target=_publish_until_killed, args=(path, metrics.to_dict(), child))
    daemon.start()
    child.close()
    try:
        for attempt in range(2):
            if attempt:
                reader.send("refresh")
            assert reader.poll(20) and reader.recv() == "ready"
            assert is_ready_file(path)
            if not attempt:
                # A byte-for-byte copy is not the live publisher's file.
                copy = tmp_path / "copied-ready.json"
                copy.write_bytes(path.read_bytes())
                assert not is_ready_file(copy)
                assert is_ready_file(path)
                first = path.stat()
            else:
                assert first.st_ino != path.stat().st_ino
        original = path.read_bytes()
    finally:
        daemon.kill()
        daemon.join(10)
        reader.close()
    assert daemon.exitcode is not None and daemon.exitcode < 0
    assert path.read_bytes() == original
    assert _health(argparse.Namespace(ready_file=path, json=True)) == 1
    assert json.loads(capsys.readouterr().out)["ready"] is False
    assert not is_ready_file(path)
    assert path.read_bytes() == original


@pytest.mark.asyncio
async def test_account_verification_status_is_private_and_advisory(tmp_path, capsys, monkeypatch):
    from custos.core import readiness

    now = [10.0]
    monkeypatch.setattr(readiness, "monotonic", lambda: now[0])
    check = readiness.AccountVerificationHealth()
    assert check.report() is None
    now[0] += 181
    assert check.report() == "unavailable"
    check.record("awaiting_probe")
    assert check.report() == "awaiting_probe"
    path = tmp_path / "ready.json"
    metrics = await RunnerFactOutbox(tmp_path / "state.sqlite3").runtime_metrics()
    marker = ReadinessFile(path, "tenant", "runner", "cred", 1, "2099-01-01T00:00:00Z", "key")

    def publish(status, admission="accepted"):
        marker.mark_ready(
            strategy_id=None,
            nats_connected=True,
            deployment_subscription=True,
            transport_modes={"live": True},
            runtime_metrics=metrics.to_dict(),
            live_admission=admission,
            account_verification=status,
        )

    check.record("current")
    assert check.report() == "current"
    now[0] += 181
    publish(check.report())
    assert _health(argparse.Namespace(ready_file=path, json=True)) == 0
    assert json.loads(capsys.readouterr().out)["account_verification"] == "unavailable"
    publish("current", "absent")
    assert not is_ready_file(path)
    raw = path.read_bytes()
    for invalid in ("private", {"id": 123}, False):
        with pytest.raises(ValueError):
            publish(invalid)
        assert path.read_bytes() == raw
        path.write_text(json.dumps(json.loads(raw) | {"account_verification": invalid}))
        assert read_health_file(path) is None
        path.write_bytes(raw)
    marker.clear()


@pytest.mark.asyncio
async def test_wallet_diagnostics_are_optional_and_never_open_or_close_live(tmp_path, capsys):
    path = tmp_path / "ready.json"
    metrics = await RunnerFactOutbox(tmp_path / "state.sqlite3").runtime_metrics()
    marker = ReadinessFile(path, "tenant", "runner", "cred", 1, "2099-01-01T00:00:00Z", "key")
    instance = "20000000-0000-4000-8000-000000000001"
    diagnostics = {
        instance: {"last_read_at": "2026-12-01T00:00:00Z", "reason": "credential_refused"}
    }

    def publish(admission, readings):
        marker.mark_ready(
            strategy_id=None,
            nats_connected=True,
            deployment_subscription=True,
            transport_modes={"live": True},
            runtime_metrics=metrics.to_dict(),
            live_admission=admission,
            wallet_readings=readings,
        )

    publish("accepted", diagnostics)
    assert _health(argparse.Namespace(ready_file=path, json=True)) == 0
    assert json.loads(capsys.readouterr().out)["wallet_readings"] == diagnostics
    publish("absent", diagnostics)
    assert not is_ready_file(path)
    raw = path.read_bytes()
    for row in ({"reason": "secret"}, {"uid": "123"}, {"last_read_at": "invalid"}, {"balance": 12}):
        invalid = {instance: diagnostics[instance] | row}
        with pytest.raises(ValueError):
            publish("accepted", invalid)
        assert path.read_bytes() == raw
        path.write_text(json.dumps(json.loads(raw) | {"wallet_readings": invalid}))
        assert read_health_file(path) is None
        path.write_bytes(raw)
    marker.clear()


@pytest.mark.parametrize("expires", ["commands", "credential"])
async def test_health_rechecks_the_deadline_after_the_last_publication(
    tmp_path: Path, monkeypatch, capsys, expires: str
) -> None:
    from custos.core import readiness

    published = datetime(2026, 12, 1, tzinfo=UTC)
    deadline = published + timedelta(minutes=3)
    later = deadline + timedelta(minutes=5)

    class Clock(datetime):
        at = published

        @classmethod
        def now(cls, tz=None):
            return cls.at.astimezone(tz)

    monkeypatch.setattr(readiness, "datetime", Clock)
    path = tmp_path / "ready.json"
    metrics = await RunnerFactOutbox(tmp_path / "runner.sqlite3").runtime_metrics()
    marker = ReadinessFile(
        path,
        "tenant-a",
        "runner-a",
        "00000000-0000-4000-8000-000000000001",
        1,
        (deadline if expires == "credential" else later).isoformat(),
        "machine-key-a",
    )
    commands = {
        "unheard_since": published.isoformat(),
        "unhealthy_from": (deadline if expires == "commands" else later).isoformat(),
        "reason": "live: the broker does not have the consumer",
    }
    args = argparse.Namespace(ready_file=path, json=True)
    settings = dict(
        strategy_id=None,
        nats_connected=True,
        deployment_subscription=True,
        transport_modes={"live": True},
        runtime_metrics=metrics.to_dict(),
        live_admission="accepted",
    )
    marker.mark_ready(commands=commands, **settings)
    snapshot = path.read_bytes()
    assert _health(args) == 0
    assert json.loads(capsys.readouterr().out)["ready"] is True

    Clock.at = deadline
    assert _health(args) == 1
    actual = json.loads(capsys.readouterr().out)
    assert actual == {**json.loads(snapshot), "ready": False}
    assert path.read_bytes() == snapshot

    assert _health(argparse.Namespace(ready_file=path, json=False)) == 1
    message = capsys.readouterr().err
    assert ("stop" in message) is (expires == "commands")
    assert ("machine credential" in message) is (expires == "credential")
    if expires == "commands":
        marker.mark_ready(commands=dict.fromkeys(commands), **settings)
        assert _health(args) == 0
        assert json.loads(capsys.readouterr().out)["ready"] is True
    marker.clear()


async def test_command_health_reports_loss_and_recovery_once(tmp_path: Path) -> None:
    import asyncio
    from types import SimpleNamespace

    from structlog.testing import capture_logs

    from custos.cli._daemon import _publish_runtime_readiness
    from custos.core.live_admission import not_admitted

    stop = asyncio.Event()
    overdue = {
        "unheard_since": "2020-01-01T00:00:00Z",
        "unhealthy_from": "2020-01-01T00:03:00Z",
        "reason": "testnet: the broker does not have the consumer",
    }
    clear = dict.fromkeys(overdue)
    grace = {**overdue, "unhealthy_from": "2099-01-01T00:00:00Z"}
    readings = iter([clear, grace, overdue, overdue, clear, clear, overdue, clear])
    published = []

    def publish(**fields):
        assert fields["account_verification"] == "unavailable"
        published.append(fields["commands"])
        if len(published) == 8:
            stop.set()

    with capture_logs() as logs:
        await _publish_runtime_readiness(
            stop,
            readiness=SimpleNamespace(mark_ready=publish),
            live_admission=not_admitted(),
            fact_outbox=RunnerFactOutbox(tmp_path / "outbox.sqlite3"),
            clients={},
            transport_profiles={},
            fact_publisher=SimpleNamespace(),
            control=SimpleNamespace(bound=True, commands=lambda: next(readings)),
            account_health=SimpleNamespace(report=lambda: "unavailable"),
            artifact_cache_dir=tmp_path,
            artifact_activation_dir=tmp_path,
            artifact_quarantine_dir=tmp_path,
            interval_seconds=0.001,
        )
    assert published == [clear, grace, overdue, overdue, clear, clear, overdue, clear]
    changes = [row for row in logs if row["event"].startswith("runner_commands_")]
    assert [row["event"] for row in changes] == [
        "runner_commands_unheard",
        "runner_commands_heard_again",
    ] * 2
    assert changes[0]["unheard_since"] == overdue["unheard_since"]
    assert changes[0]["log_level"] == "error"
