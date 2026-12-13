from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from custos.cli._daemon import _shutdown_in_order, _supervise_long_running_tasks


@pytest.mark.asyncio
async def test_unexpected_long_running_task_failure_cancels_siblings_and_raises() -> None:
    stop = asyncio.Event()
    sibling_cancelled = asyncio.Event()

    async def fails() -> None:
        await asyncio.sleep(0)
        raise RuntimeError("engine loop failed")

    async def sibling() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            sibling_cancelled.set()

    tasks = [asyncio.create_task(fails()), asyncio.create_task(sibling())]
    with pytest.raises(RuntimeError, match="engine loop failed"):
        await _supervise_long_running_tasks(tasks, stop)

    assert stop.is_set()
    assert sibling_cancelled.is_set()
    assert all(task.done() for task in tasks)


@pytest.mark.asyncio
async def test_daemon_shutdown_stops_deployments_flushes_facts_then_closes_transports() -> None:
    events: list[str] = []
    stop = asyncio.Event()

    class Host:
        async def close(self) -> None:
            events.append("stop_deployments")

    class Outbox:
        async def pending_counts(self):
            return (0, 0)

    class Publisher:
        async def drain_once(self) -> int:
            events.append("flush_facts")
            return 0

        async def close(self) -> None:
            events.append("close_publisher")

    class Client:
        async def close(self) -> None:
            events.append("close_nats")

    class Runtime:
        async def close_recoveries(self) -> None:
            events.append("cancel_recoveries")

        async def close_pending_stops(self) -> None:
            events.append("cancel_pending_stops")

    await _shutdown_in_order(
        stop=stop,
        tasks=[],
        host=Host(),
        fact_outbox=Outbox(),
        fact_publisher=Publisher(),
        clients={"sandbox": Client()},
        command_runtime=Runtime(),
    )

    assert stop.is_set()
    # A recovery still starting an engine is cancelled before the deployments
    # are stopped, or it could start one after the host was closed; so is a
    # background stop still waiting to retry a refused replacement's stop.
    assert events == [
        "cancel_recoveries",
        "cancel_pending_stops",
        "stop_deployments",
        "flush_facts",
        "close_publisher",
        "close_nats",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("counts", "delivered", "rounds"),
    [
        ((1, 0), 0, 2),
        ((0, 1), 0, 2),
        ((1, 1), 1, 8),
        ((0, 3), 1, 8),
    ],
)
async def test_shutdown_limits_retries_and_reports_both_queues(counts, delivered, rounds):
    publisher = AsyncMock()
    publisher.drain_once.return_value = delivered
    outbox = AsyncMock()
    outbox.pending_counts.return_value = counts
    with patch("custos.cli._daemon._slog") as logger:
        await _shutdown_in_order(
            stop=asyncio.Event(),
            tasks=[],
            host=None,
            fact_outbox=outbox,
            fact_publisher=publisher,
            clients={},
        )
    assert publisher.drain_once.await_count == rounds
    publisher.close.assert_awaited_once()
    logger.warning.assert_called_once_with(
        "runner_fact_shutdown_flush_incomplete",
        pending_batches=counts[0],
        pending_signals=counts[1],
    )


@pytest.mark.asyncio
async def test_shutdown_reports_unknown_backlog_and_closes_transports_after_count_error():
    publisher = AsyncMock()
    publisher.drain_once.return_value = 1
    outbox = AsyncMock()
    outbox.pending_counts.side_effect = OSError("fixture count failed")
    client = AsyncMock()
    with patch("custos.cli._daemon.log") as logger:
        await _shutdown_in_order(
            stop=asyncio.Event(),
            tasks=[],
            host=None,
            fact_outbox=outbox,
            fact_publisher=publisher,
            clients={"sandbox": client},
        )
    logger.warning.assert_called_once_with(
        "runner_fact_shutdown_flush_failed", extra={"error_type": "OSError"}
    )
    publisher.drain_once.assert_awaited_once()
    publisher.close.assert_awaited_once()
    client.close.assert_awaited_once()
