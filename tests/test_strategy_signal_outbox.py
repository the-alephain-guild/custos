from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID

import pytest

from custos.cli import _daemon
from custos.core.runner_fact import (
    RunnerFactAuthority,
    RunnerFactIdentity,
    RunnerFactJetStreamPublisher,
    RunnerFactOutbox,
)


def _authority() -> RunnerFactAuthority:
    return RunnerFactAuthority(
        tenant_id="tenant-a",
        trading_mode="testnet",
        runner_id=UUID("10000000-0000-4000-8000-000000000001"),
        deployment_instance_id=UUID("20000000-0000-4000-8000-000000000001"),
        deployment_spec_id=UUID("30000000-0000-4000-8000-000000000001"),
        deployment_spec_digest="a" * 64,
        generation=3,
        strategy_id=UUID("40000000-0000-4000-8000-000000000001"),
        capability_version_id=UUID("50000000-0000-4000-8000-000000000001"),
        capability_version=2,
        capability_manifest_digest="b" * 64,
    )


def _identity() -> RunnerFactIdentity:
    return RunnerFactIdentity.from_private_bytes(
        bytes(range(32)),
        "ed25519-56475aa75463474c0285df5dbf2bcab7",
    )


@pytest.mark.asyncio
async def test_signal_survives_restart_with_exact_capability_scope(tmp_path) -> None:
    database = tmp_path / "runner-state.sqlite3"
    outbox = RunnerFactOutbox(database)
    fact_id = UUID("60000000-0000-4000-8000-000000000001")

    inserted = await outbox.enqueue_strategy_signal(
        _authority(),
        _identity(),
        fact_id=fact_id,
        instrument="BTC-USDT",
        timeframe="1m",
        direction="long",
        occurred_at=datetime(2026, 8, 13, 2, 0, tzinfo=UTC),
        input_digest="c" * 64,
        strategy_version="supertrend-v1",
        trace_id=UUID("70000000-0000-4000-8000-000000000001"),
    )
    assert inserted == fact_id

    pending = await RunnerFactOutbox(database).pending_strategy_signals()
    assert len(pending) == 1
    document = json.loads(pending[0].payload)
    assert document["source_sequence"] == 1
    assert document["capability_version_id"] == "50000000-0000-4000-8000-000000000001"
    assert document["capability_version"] == 2
    assert document["capability_manifest_digest"] == "b" * 64
    assert pending[0].subject == document["subject"]


@pytest.mark.asyncio
async def test_signal_replay_does_not_allocate_a_second_sequence(tmp_path) -> None:
    outbox = RunnerFactOutbox(tmp_path / "runner-state.sqlite3")
    values = dict(
        fact_id=UUID("60000000-0000-4000-8000-000000000001"),
        instrument="BTC-USDT",
        timeframe="1m",
        direction="long",
        occurred_at=datetime(2026, 8, 13, 2, 0, tzinfo=UTC),
        input_digest="c" * 64,
        strategy_version="supertrend-v1",
        trace_id=UUID("70000000-0000-4000-8000-000000000001"),
    )
    assert await outbox.enqueue_strategy_signal(_authority(), _identity(), **values)
    assert await outbox.enqueue_strategy_signal(_authority(), _identity(), **values) is None
    assert len(await outbox.pending_strategy_signals()) == 1


class _SignalPubAck:
    stream = "CRUCIBLE_STRATEGY_SIGNAL_V1"
    seq = 9
    domain = "SIM"
    duplicate = False


class _SignalJetStream:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bytes, dict[str, str]]] = []

    async def publish(
        self,
        subject: str,
        payload: bytes,
        *,
        headers: dict[str, str],
        timeout: float,
    ) -> _SignalPubAck:
        del timeout
        self.calls.append((subject, payload, headers))
        return _SignalPubAck()


class _ConnectedNats:
    is_connected = True
    is_closed = False

    async def drain(self) -> None:
        self.is_connected = False

    async def close(self) -> None:
        self.is_closed = True


class _SignalTransport:
    def assert_active(self) -> None:
        return None

    def assert_publish_subject(self, subject: str) -> None:
        assert subject.startswith("crucible.runner.strategy-signal.v1.")


@pytest.mark.asyncio
async def test_signal_is_retired_only_after_jetstream_puback(tmp_path) -> None:
    database = tmp_path / "runner-state.sqlite3"
    outbox = RunnerFactOutbox(database)
    fact_id = await outbox.enqueue_strategy_signal(
        _authority(),
        _identity(),
        fact_id=UUID("60000000-0000-4000-8000-000000000001"),
        instrument="BTC-USDT",
        timeframe="1m",
        direction="long",
        occurred_at=datetime(2026, 8, 13, 2, 0, tzinfo=UTC),
        input_digest="c" * 64,
        strategy_version="supertrend-v1",
        trace_id=UUID("70000000-0000-4000-8000-000000000001"),
    )
    assert fact_id is not None
    jetstream = _SignalJetStream()
    publisher = RunnerFactJetStreamPublisher(
        connection_profiles={"testnet": _SignalTransport()},
        outbox=outbox,
        runner_id=_authority().runner_id,
        authority_guard=lambda: None,
    )
    publisher._nats = {"testnet": _ConnectedNats()}  # noqa: SLF001
    publisher._jetstreams = {"testnet": jetstream}  # noqa: SLF001

    assert await publisher.drain_once() == 1
    assert await outbox.pending_strategy_signals() == []
    receipt = await RunnerFactOutbox(database).strategy_signal_publication_receipt(fact_id)
    assert receipt is not None
    assert receipt.broker_stream == "CRUCIBLE_STRATEGY_SIGNAL_V1"
    assert receipt.broker_sequence == 9
    assert jetstream.calls[0][2] == {"Nats-Msg-Id": str(fact_id)}


@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [0, 1, 2])
async def test_shutdown_drains_signal_only_backlog_or_reports_it(tmp_path, failures) -> None:
    database = tmp_path / "signal-shutdown.sqlite3"
    outbox = RunnerFactOutbox(database)
    fact_id = await outbox.enqueue_strategy_signal(
        _authority(),
        _identity(),
        fact_id=UUID("60000000-0000-4000-8000-000000000001"),
        instrument="BTC-USDT",
        timeframe="1m",
        direction="long",
        occurred_at=datetime(2026, 8, 13, 2, 0, tzinfo=UTC),
        input_digest="c" * 64,
        strategy_version="supertrend-v1",
        trace_id=UUID("70000000-0000-4000-8000-000000000001"),
    )
    assert fact_id is not None
    assert await outbox.pending_counts() == (0, 1)
    pending = (await outbox.pending_strategy_signals())[0]

    class Broker(_SignalJetStream):
        async def publish(self, *args, **kwargs):
            ack = await super().publish(*args, **kwargs)
            if len(self.calls) <= failures:
                raise TimeoutError("no acknowledgement")
            return ack

    def connected_publisher(connection):
        publisher = RunnerFactJetStreamPublisher(
            connection_profiles={"testnet": _SignalTransport()},
            outbox=RunnerFactOutbox(database),
            runner_id=_authority().runner_id,
            authority_guard=lambda: None,
        )
        publisher._nats = {"testnet": connection}
        publisher._jetstreams = {"testnet": broker}
        return publisher

    broker = Broker()
    connection = _ConnectedNats()
    with patch.object(_daemon, "_slog") as logger:
        await _daemon._shutdown_in_order(
            stop=asyncio.Event(),
            tasks=[],
            host=None,
            fact_outbox=outbox,
            fact_publisher=connected_publisher(connection),
            clients={},
        )
    assert connection.is_closed
    reopened = RunnerFactOutbox(database)
    if failures == 2:
        logger.warning.assert_called_once_with(
            "runner_fact_shutdown_flush_incomplete", pending_batches=0, pending_signals=1
        )
        assert len(broker.calls) == 2
        assert await reopened.pending_counts() == (0, 1)
        assert await reopened.strategy_signal_publication_receipt(fact_id) is None
        # Restart republishes the original durable bytes and message ID.
        publisher = connected_publisher(_ConnectedNats())
        assert await publisher.drain_once() == 1
        await publisher.close()
    else:
        logger.warning.assert_not_called()
    assert await reopened.pending_counts() == (0, 0)
    assert await reopened.strategy_signal_publication_receipt(fact_id) is not None
    assert broker.calls == [(pending.subject, pending.payload, {"Nats-Msg-Id": str(fact_id)})] * (
        failures + 1
    )
