"""Local-only supervision, restart and shutdown with a simulated exchange."""

import asyncio
import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custos.core.probe_supervisor import (
    Poll,
    ProbeSupervisor,
    configured_supervisor,
    recover_before_connect,
)
from custos.engines.nautilus.binance_rest import BinanceTimeout
from tests.engines.nautilus.test_binance_order_probe import local as local
from tests.test_managed_account import job as job
from tests.test_managed_probe import managed as managed
from tests.test_order_probe_evidence import EXPECTED
from tests.test_probe_fence import fence as fence


def setup_supervisor(worker, *, enabled=True, refusal=None):
    admission = SimpleNamespace(probe_refusal=AsyncMock(return_value=refusal), alarms=Mock())
    service = configured_supervisor(
        worker.verifier,
        enabled=enabled,
        registry=worker.host.fence.registry,
        store=worker.host.risk.store,
        admission=admission,
        stop=asyncio.Event(),
    )
    if service:
        service.worker = replace(service.worker, clock=worker.clock)
    return service, admission


@pytest.mark.asyncio
async def test_ordinary_verification_does_not_authorize_a_probe(local):
    worker, venue = local
    service, admission = setup_supervisor(worker, enabled=False)
    assert service is None
    with pytest.raises(ValueError, match="registered platform"):
        configured_supervisor(
            worker.verifier,
            enabled=True,
            registry=None,
            store=worker.host.risk.store,
            admission=admission,
            stop=asyncio.Event(),
        )
    assert not venue.sent


@pytest.mark.asyncio
async def test_refused_runtime_never_opens_venue_vault(local):
    worker, venue = local
    service, admission = setup_supervisor(worker, refusal="candidate_revoked")
    assert await asyncio.to_thread(service.poll) == Poll("not_admitted", False)
    worker.verifier.vault.decrypt.assert_not_called()
    assert not venue.sent
    admission.probe_refusal.assert_awaited_once()


@pytest.mark.asyncio
async def test_real_supervisor_checks_policy_and_discharge_of_reservation(local):
    worker, venue = local
    service, admission = setup_supervisor(worker)
    assert await asyncio.to_thread(service.poll) == Poll("handed_off", False)
    assert admission.probe_refusal.await_count >= 3
    assert len(venue.sent) == len(venue.cancelled) == 1
    assert not worker.host.pending(EXPECTED.approval_id)


@pytest.mark.asyncio
async def test_revocation_after_confirmation_refuses_the_post(local):
    worker, venue = local
    service, admission = setup_supervisor(worker)
    admission.probe_refusal.side_effect = [None, "revoked_candidate_digest"]
    assert await asyncio.to_thread(service.poll) == Poll("review_required", False)
    assert not venue.sent
    assert venue.env.stops and not venue.env.closes


@pytest.mark.asyncio
async def test_disabled_after_restart_still_recovers_without_admission(local):
    worker, venue = local
    venue.fail = "lost"
    with pytest.raises(BinanceTimeout):
        worker.advance()
    service, admission = setup_supervisor(worker, enabled=False)
    assert service.worker.cancellation_pending()
    assert await asyncio.to_thread(service.poll) == Poll("handed_off", False)
    assert len(venue.sent) == len(venue.cancelled) == 1
    assert await asyncio.to_thread(service.poll) == Poll("not_admitted", False)
    admission.probe_refusal.assert_not_awaited()


def test_early_recovery_cancels_before_any_control_traffic(local, monkeypatch):
    worker, venue = local
    venue.fail = "lost"
    with pytest.raises(BinanceTimeout):
        worker.advance()
    worker.verifier.client.post.side_effect = AssertionError("must not require CONTROL")
    from custos.core import probe_supervisor

    monkeypatch.setattr(probe_supervisor, "datetime", SimpleNamespace(now=lambda _: worker.clock()))
    venue.fail = "resting"
    assert not recover_before_connect(worker.verifier, worker.host.fence.registry)
    venue.fail = ""
    assert recover_before_connect(worker.verifier, worker.host.fence.registry)
    assert len(venue.cancelled) == 2 and len(venue.sent) == 1
    assert worker.host.pending(EXPECTED.approval_id)


@pytest.mark.asyncio
async def test_shutdown_drains_inflight_work_then_makes_a_recovery_only_pass():
    entered = threading.Event()
    release = threading.Event()
    calls = []
    running = False

    def advance(*, allow_new):
        nonlocal running
        calls.append(allow_new)
        if allow_new:
            running = True
            entered.set()
            assert release.wait(timeout=5)
            raise TimeoutError("private exchange failure")
        if running:
            running = False
            return "review_required"
        return "idle"

    worker = SimpleNamespace(advance=advance, cancellation_pending=lambda: running)
    alarms = Mock()
    supervisor = ProbeSupervisor(worker, asyncio.Event(), lambda: True, alarms)
    task = asyncio.create_task(supervisor.run())
    assert await asyncio.to_thread(entered.wait, 3)
    supervisor.stop.set()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=4)
    assert calls == [False, True, False] and not running
    assert "private exchange" not in str(alarms.mock_calls)
    assert "cancellation_pending" in str(alarms.mock_calls)


@pytest.mark.asyncio
async def test_backoff_continues_without_starting_new_work(monkeypatch):
    service = ProbeSupervisor(Mock(), asyncio.Event(), lambda: True, Mock())
    waits = []

    def advance(*, allow_new):
        assert not allow_new
        return "review_required"

    service.worker.advance.side_effect = advance
    service.worker.cancellation_pending.return_value = True

    async def wait(awaitable, *, timeout):
        awaitable.close()
        waits.append(timeout)
        if len(waits) == 5:
            service.stop.set()
        raise TimeoutError

    monkeypatch.setattr(asyncio, "wait_for", wait)
    await service.run()
    assert waits == [1, 2, 4, 8, 8]
    assert service.worker.advance.call_count == 6


@pytest.mark.asyncio
async def test_an_active_account_is_not_reopened_for_regular_preflight(local, monkeypatch):
    worker, venue = local
    service, _ = setup_supervisor(worker)
    assert await asyncio.to_thread(service.poll) == Poll("handed_off", False)
    from custos.engines.nautilus.binance_order_probe import BinanceProbeHost

    monkeypatch.setattr(BinanceProbeHost, "has_live_instance", lambda self, uid: True)
    calls = worker.verifier.vault.decrypt.call_count
    assert await asyncio.to_thread(service.poll) == Poll("in_use", False)
    assert worker.verifier.vault.decrypt.call_count == calls
    assert len(venue.sent) == 1


@pytest.mark.asyncio
async def test_shutdown_while_writing_hold_cannot_reach_order_endpoint(local, monkeypatch):
    worker, venue = local
    service, _ = setup_supervisor(worker)
    from custos.core.probe_fence import ProbeLease

    arm = ProbeLease.arm

    def interrupted(lease):
        arm(lease)
        service.closing.set()

    monkeypatch.setattr(ProbeLease, "arm", interrupted)
    assert await asyncio.to_thread(service.poll) == Poll("review_required", False)
    assert not venue.sent and worker.host.pending(EXPECTED.approval_id)


@pytest.mark.asyncio
async def test_daemon_boot_cancels_before_unavailable_remote_authentication(
    local, monkeypatch, tmp_path
):
    from custos.cli import _daemon
    from custos.core import account_verification, probe_supervisor

    worker, venue = local
    venue.fail = "lost"
    with pytest.raises(BinanceTimeout):
        worker.advance()
    registry = worker.host.fence.registry
    args = SimpleNamespace(
        runtime_admission=object(),
        runner_toml_path=tmp_path / "runner.toml",
        ready_file=tmp_path / "ready",
        machine_vault=tmp_path / "machine",
        runner_capability=tmp_path / "capability",
        enabled_modes=["live"],
        reconcile=True,
        engine="nautilus",
    )
    metadata = SimpleNamespace(backend_url="https://fixture.invalid")
    client = Mock()

    def offline(*, require_live):
        assert require_live
        assert len(venue.cancelled) == 1
        raise ConnectionError("synthetic outage")

    client.verify_active.side_effect = offline
    monkeypatch.setenv("CUSTOS_ACCOUNT_VERIFICATION_DIR", str(tmp_path))
    monkeypatch.setenv("CUSTOS_ORDER_PROBE_ENABLED", "0")
    monkeypatch.setattr(_daemon.RunnerToml, "read", lambda _: metadata)
    local_key = SimpleNamespace(assert_binding=Mock())
    monkeypatch.setattr(
        _daemon, "MachineCredentialVault", lambda _: SimpleNamespace(load=lambda: local_key)
    )
    monkeypatch.setattr(_daemon, "MachineCredentialHttpClient", lambda *_: client)
    monkeypatch.setattr(_daemon, "_build_vault", lambda _: worker.verifier.vault)
    monkeypatch.setattr(_daemon.RunnerCapabilityReceipt, "load", lambda _: object())
    monkeypatch.setattr(account_verification, "configured_verifier", lambda **_: worker.verifier)
    monkeypatch.setattr(probe_supervisor, "datetime", SimpleNamespace(now=lambda _: worker.clock()))
    monkeypatch.setattr(
        _daemon.PlatformProcessRegistry,
        "open_machine_authority",
        lambda: _daemon.PlatformProcessRegistry.open_registered(registry.binding),
    )
    venue.fail = ""
    with pytest.raises(ConnectionError, match="synthetic outage"):
        await _daemon.run_daemon(args)
    assert len(venue.sent) == len(venue.cancelled) == 1
    assert worker.host.pending(EXPECTED.approval_id)
    assert not venue.env.closes
    for settings in [{"reconcile": False}, {"enabled_modes": ["testnet"]}, {"engine": "simulator"}]:
        monkeypatch.setenv("CUSTOS_ORDER_PROBE_ENABLED", "1")
        with pytest.raises(ValueError, match="require explicit live"):
            await _daemon.run_daemon(SimpleNamespace(**(vars(args) | settings)))
    assert client.verify_active.call_count == 1


@pytest.mark.asyncio
async def test_slow_investigation_never_blocks_a_cancel_retry_or_overlaps_another():
    entered = threading.Event()
    finish = threading.Event()
    observed = []
    worker = Mock()
    worker.advance.return_value = "review_required"
    worker.cancellation_pending.return_value = True

    def recheck(*args):
        observed.append("query")
        entered.set()
        assert finish.wait(5)

    service = ProbeSupervisor(worker, asyncio.Event(), lambda: True, Mock(), recheck=recheck)
    task = asyncio.create_task(service.run())
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        for _ in range(30):
            if worker.advance.call_count >= 2:
                break
            await asyncio.sleep(0.1)
        assert worker.advance.call_count >= 2
        assert observed == ["query"]
    finally:
        service.stop.set()
        finish.set()
        await asyncio.wait_for(task, 5)
    assert not service.investigating.is_set()
