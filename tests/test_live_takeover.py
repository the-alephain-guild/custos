"""A released Binance deployment goes on only as the generation that was released.

Real store, real lifecycle and real coordinator, as in ``test_live_admission_runtime``. The
release itself is given: what the store answers for one is tested with the real signatures in
``test_opening_release_ack_transaction``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from custos.contracts.deployment import canonical_deployment_spec_digest
from custos.core.runner_command_runtime import RunnerCommandRuntimeStatus
from tests import test_runner_replacement_failure_modes as replacement
from tests.live_admission_fixture import Host, running_image
from tests.signed_file_fixture import Authority
from tests.test_live_admission_runtime import Live, expire, live_command

REFUSED = "live_takeover_refused:new_generation_unsupported"


def spot_command(*, mutate_event: Any = None) -> tuple[bytes, str, Any]:
    def spot(event: dict[str, Any]) -> None:
        spec = event["payload"]["deployment_spec"]
        assert spec["execution_config"]["connector"] == "binance_perpetual"
        spec["execution_config"]["connector"] = "binance"
        event["payload"]["deployment_spec_digest"] = canonical_deployment_spec_digest(spec)
        if mutate_event is not None:
            mutate_event(event)

    return live_command(mutate_event=spot)


@pytest.fixture(scope="module")
def authority() -> Authority:
    return Authority()


def scenario(
    tmp_path: Path, authority: Authority, monkeypatch: pytest.MonkeyPatch, command: Any
) -> Live:
    monkeypatch.setattr(replacement, "_verified_command", command)
    running_image(monkeypatch, tmp_path)
    return Live(tmp_path, Host(tmp_path / "host", authority))


@pytest.fixture
def live(tmp_path: Path, authority: Authority, monkeypatch: pytest.MonkeyPatch) -> Live:
    return scenario(tmp_path, authority, monkeypatch, live_command)


def released(live: Live, generation: int | None) -> None:
    async def answer(instance: object) -> int | None:
        assert instance == live.first.command.deployment_instance_id
        return generation

    live.store.load_released_generation = answer


@pytest.mark.asyncio
async def test_a_newer_generation_of_a_released_deployment_is_refused_for_good(live: Live) -> None:
    await live.start_first_generation()
    live.running_at_signing.clear()
    released(live, 1)
    live.keys_read = 0

    result, delivery = await live.deliver_once(1)

    assert result.status is RunnerCommandRuntimeStatus.TERMINAL_REJECTED
    assert result.reason_code == REFUSED
    assert delivery.events[-1] == "term"
    assert live.keys_read == 0, "the key is not read for a command that cannot start"
    # The older generation ends before the refusal is signed, and nothing takes its place.
    assert live.engine.events == ["stop"]
    assert live.running_at_signing == [False]
    assert live.second_generation_facts() == [("retry_exhausted", "stopped")]
    assert live.supervised_generation is None
    await live.finish()


@pytest.mark.asyncio
async def test_it_is_refused_also_when_the_runner_ended_before_it_was_signed(live: Live) -> None:
    await live.start_first_generation()
    released(live, 1)
    await live.restart_runner()

    live.coordinator.schedule_recovery(live.second)
    await live.coordinator.recoveries_settled()

    assert live.engine.events == []
    assert live.keys_read == 0
    assert live.row()["quarantine_reason"] == REFUSED
    await live.finish()


@pytest.mark.asyncio
async def test_the_admission_is_judged_first(live: Live) -> None:
    await live.start_first_generation()
    released(live, 1)
    expire(live)
    result, _ = await live.deliver_once(1)
    assert result.reason_code == "live_admission_refused:promotion_receipt_expired"
    await live.finish()


@pytest.mark.asyncio
@pytest.mark.parametrize("generation", [None, 2])
async def test_what_was_not_released_before_starts(live: Live, generation: int | None) -> None:
    await live.start_first_generation()
    released(live, generation)
    result = await live.deliver()
    assert result.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
    assert live.engine.events == ["stop", "deploy"]
    await live.finish()


@pytest.mark.asyncio
async def test_the_released_generation_comes_back_after_a_crash_and_a_restart(live: Live) -> None:
    await live.run_first()
    released(live, 1)
    await live.crash()
    assert live.engine.events == ["stop", "deploy"]

    await live.restart_runner()
    await live.recover()
    assert live.engine.events[-1] == "deploy"
    assert live.row() == {"desired_status": "applied", "quarantine_reason": None}
    await live.finish()


@pytest.mark.asyncio
async def test_other_connectors_replace_a_generation_as_before(
    tmp_path: Path, authority: Authority, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = scenario(tmp_path, authority, monkeypatch, spot_command)
    await live.start_first_generation()
    released(live, 1)
    result = await live.deliver()
    assert result.status is RunnerCommandRuntimeStatus.APPLIED_ACKED
    await live.finish()


@pytest.mark.parametrize(
    ("connector", "mode", "taken_over"),
    [
        ("binance_perpetual", "live", True),
        ("binance_perpetual", "testnet", True),
        ("binance_perpetual", "sandbox", False),
        ("binance", "live", False),
        ("sodex_perpetual", "live", False),
    ],
)
def test_the_rule_covers_binance_perpetual_on_a_real_account(connector, mode, taken_over) -> None:
    from custos.core.engine_lifecycle import _takes_a_position_over

    assert _takes_a_position_over({"connector": connector}, mode) is taken_over
