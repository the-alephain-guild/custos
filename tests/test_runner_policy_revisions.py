"""What a runner does with a policy that is late, early, or at odds with the recorded one."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections import deque
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from structlog.testing import capture_logs

from custos.cli._daemon import _synchronize_runner_safety_policies
from custos.contracts.crucible_runner_safety_policy import (
    CrucibleRunnerSafetyPolicyAuthenticator,
    RunnerAggregateCapPolicyRefV1,
    VerifiedRunnerSafetyPolicy,
)
from custos.core.runner_control_consumer import RunnerControlConsumerV1
from custos.core.runner_fact import (
    RunnerPolicyIdentityDecision,
    RunnerPostTradeRiskBreach,
    RunnerStateAuthorityError,
    RunnerStateStore,
)
from tests.test_runner_policy_runtime import (
    POLICY_IDS,
    RUNNER_ID,
    TENANT_ID,
    _policy_authenticator,
    _PolicyClient,
    _prior,
    _store,
    _verified_policy,
)

FIXTURES = Path(__file__).parent / "fixtures"
INSTANCE = UUID("40000000-0000-4000-8000-000000000001")
EXPIRY = "2099-01-01T00:00:00Z"
KEY = Ed25519PrivateKey.generate()
NEWER = RunnerPolicyIdentityDecision.NEWER
IDEMPOTENT = RunnerPolicyIdentityDecision.IDEMPOTENT
SUPERSEDED = RunnerPolicyIdentityDecision.SUPERSEDED
CONFLICT = RunnerPolicyIdentityDecision.CONFLICT


def _policy(revision: int, **changes) -> VerifiedRunnerSafetyPolicy:
    if revision > 1 and "previous" not in changes:
        changes["previous"] = _prior(_policy(revision - 1))
    return _verified_policy(KEY, revision=revision, expires_at=EXPIRY, **changes)


def _other_previous(revision: int, **changes) -> RunnerAggregateCapPolicyRefV1:
    return _prior(_policy(revision)).model_copy(update=changes)


def _deploy(database: Path) -> None:
    columns = {
        "deployment_instance_id": str(INSTANCE),
        "tenant_id": TENANT_ID,
        "trading_mode": "sandbox",
        "runner_id": str(RUNNER_ID),
        "deployment_spec_id": str(INSTANCE),
        "deployment_spec_digest": "a" * 64,
        "generation": 1,
        "command_event_id": "command",
        "exact_subject": "subject",
        "command_fingerprint": "b" * 64,
        "verified_event_bytes_digest": "c" * 64,
        "signer_key_id": "command-key",
        "signature_profile": "test",
        "verification_receipt": "{}",
        "canonical_command": "{}",
        "exact_event_bytes": b"{}",
        "desired_status": "active",
        "updated_at_ns": 1,
    }
    with sqlite3.connect(database) as connection:
        connection.execute(
            f"INSERT INTO desired_deployments ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' * len(columns))})",
            tuple(columns.values()),
        )


@pytest.fixture
def store(tmp_path: Path) -> RunnerStateStore:
    database = tmp_path / "runner-state.sqlite3"
    opened = _store(database)
    _deploy(database)
    return opened


def _open_risk(store: RunnerStateStore, order: str, policy: int, notional: str = "10") -> None:
    store.reserve_order_notional_sync(
        event_id=f"reserve-{order}",
        deployment_instance_id=INSTANCE,
        client_order_id=order,
        policy_id=POLICY_IDS[policy],
        requested_notional=Decimal(notional),
    )


async def _recorded_revision(store: RunnerStateStore) -> int:
    return (await store.load_recorded_runner_safety_policy("sandbox")).policy.revision


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [1, 2, 4])
async def test_a_runner_without_a_policy_takes_whichever_revision_is_current(store, first):
    result = await store.record_verified_runner_safety_policy(_policy(first))
    assert (result.decision, result.recorded_revision) == (NEWER, None)
    assert await _recorded_revision(store) == first
    _open_risk(store, "order", first)


@pytest.mark.asyncio
async def test_a_runner_that_missed_revisions_takes_the_current_one(store):
    await store.record_verified_runner_safety_policy(_policy(1))
    result = await store.record_verified_runner_safety_policy(_policy(4))
    assert (result.decision, result.recorded_revision) == (NEWER, 1)
    assert await _recorded_revision(store) == 4
    _open_risk(store, "order", 4)
    with pytest.raises(RunnerStateAuthorityError, match="current effective"):
        _open_risk(store, "late-order", 1)


@pytest.mark.asyncio
async def test_an_older_revision_never_replaces_a_later_one(store):
    await store.record_verified_runner_safety_policy(_policy(3))
    for older in (_policy(1), _policy(2), _policy(2, max_total="100000")):
        result = await store.record_verified_runner_safety_policy(older)
        assert (result.decision, result.committed) == (SUPERSEDED, False)
        assert result.recorded_revision == 3
    assert await _recorded_revision(store) == 3
    _open_risk(store, "order", 3)


@pytest.mark.asyncio
async def test_the_recorded_revision_may_arrive_again(store):
    await store.record_verified_runner_safety_policy(_policy(2))
    result = await store.record_verified_runner_safety_policy(_policy(2))
    assert (result.decision, result.committed) == (IDEMPOTENT, False)
    _open_risk(store, "order", 2)


def _conflicts() -> dict[str, tuple[VerifiedRunnerSafetyPolicy, str]]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(POLICY_IDS, 3, POLICY_IDS[1])
        known_id = _policy(3, previous=_other_previous(2))
    return {
        "same revision": (_policy(2, max_total="501"), "same_revision_differs"),
        "another previous digest": (
            _policy(3, previous=_other_previous(2, policy_digest="0" * 64)),
            "predecessor_differs",
        ),
        "another previous id": (
            _policy(3, previous=_other_previous(2, policy_id=POLICY_IDS[4])),
            "predecessor_differs",
        ),
        "next in another currency": (
            _policy(3, settlement_currency="USD"),
            "settlement_currency_differs",
        ),
        "later in another currency": (
            _policy(4, settlement_currency="USD"),
            "settlement_currency_differs",
        ),
        "a recorded id": (known_id, "policy_id_reused"),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(_conflicts()))
async def test_a_policy_at_odds_with_the_recorded_one_stops_only_added_risk(tmp_path, case):
    database = tmp_path / "runner-state.sqlite3"
    store = _store(database)
    _deploy(database)
    await store.record_verified_runner_safety_policy(_policy(1))
    await store.record_verified_runner_safety_policy(_policy(2))
    _open_risk(store, "held", 2)

    policy, why = _conflicts()[case]
    result = await store.record_verified_runner_safety_policy(policy)
    assert (result.decision, result.committed) == (CONFLICT, False)
    assert result.reason_code == why
    assert await _recorded_revision(store) == 2

    restarted = _store(database)
    for opened in (store, restarted):
        with pytest.raises(RunnerStateAuthorityError, match="runner_policy_conflict"):
            _open_risk(opened, "added", 2)
    with pytest.raises(RunnerStateAuthorityError, match="runner_policy_conflict"):
        restarted.replace_order_reservation_sync(
            event_id="grow",
            deployment_instance_id=INSTANCE,
            client_order_id="held",
            new_reserved_notional=Decimal("11"),
        )
    restarted.replace_order_reservation_sync(
        event_id="shrink",
        deployment_instance_id=INSTANCE,
        client_order_id="held",
        new_reserved_notional=Decimal("9"),
    )
    restarted.release_order_reservation_sync(
        event_id="cancel",
        deployment_instance_id=INSTANCE,
        client_order_id="held",
        reason="canceled",
    )


@pytest.mark.asyncio
async def test_only_a_later_policy_lifts_a_conflict(store):
    await store.record_verified_runner_safety_policy(_policy(2))
    await store.record_verified_runner_safety_policy(_policy(2, max_total="501"))
    for unchanged in (_policy(1), _policy(2)):
        await store.record_verified_runner_safety_policy(unchanged)
        with pytest.raises(RunnerStateAuthorityError, match="runner_policy_conflict"):
            _open_risk(store, "added", 2)
    await store.record_verified_runner_safety_policy(_policy(3))
    _open_risk(store, "added", 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict_first", [True, False])
async def test_a_later_policy_does_not_lift_a_breached_limit(store, conflict_first):
    await store.record_verified_runner_safety_policy(_policy(1))
    _open_risk(store, "held", 1)

    async def conflict():
        result = await store.record_verified_runner_safety_policy(_policy(1, max_total="501"))
        assert result.decision is CONFLICT

    if conflict_first:
        await conflict()
    with pytest.raises(RunnerPostTradeRiskBreach):
        store.record_order_fill_sync(
            event_id="fill",
            deployment_instance_id=INSTANCE,
            client_order_id="held",
            fill_notional=Decimal("101"),
            fill_quantity=Decimal("1"),
        )
    if not conflict_first:
        await conflict()
    await store.record_verified_runner_safety_policy(_policy(2))
    with pytest.raises(RunnerStateAuthorityError, match="fill_cap_exceeded"):
        _open_risk(store, "added", 2)


@pytest.mark.asyncio
async def test_a_chain_the_control_plane_signed_is_followed_to_its_end(tmp_path):
    """Renewed, revoked, expired: exact bytes of its encoder, not of a helper written here."""
    chain = json.loads((FIXTURES / "control_plane_policy_revisions.json").read_text())
    authenticator = CrucibleRunnerSafetyPolicyAuthenticator(
        expected_tenant_id=TENANT_ID,
        expected_runner_id=RUNNER_ID,
        allowed_trading_modes=frozenset({"sandbox"}),
        signature_keys={
            chain["signature_key_id"]: Ed25519PublicKey.from_public_bytes(
                bytes.fromhex(chain["public_key"])
            )
        },
    )
    policies = [
        authenticator.verify(
            subject=sample["subject"], signed_envelope_bytes=sample["envelope"].encode()
        )
        for sample in chain["samples"]
    ]
    assert [row.policy.status for row in policies] == ["active", "active", "revoked", "expired"]

    in_order, missed = _store(tmp_path / "each.sqlite3"), _store(tmp_path / "last.sqlite3")
    for policy in policies:
        result = await in_order.record_verified_runner_safety_policy(policy)
        assert result.decision is NEWER
    await missed.record_verified_runner_safety_policy(policies[0])
    await missed.record_verified_runner_safety_policy(policies[2])
    assert await _recorded_revision(in_order) == 4
    assert await _recorded_revision(missed) == 3


class _Channel:
    """One unsettled message at a time: one that is put back comes before the next."""

    def __init__(self, *messages: tuple[str, bytes]) -> None:
        self._waiting = deque(messages)
        self.settled: list[str] = []

        self.stop = asyncio.Event()
        self._seq = 1

    async def next_msg(self, timeout: float):
        if len(self.settled) > 20:
            raise AssertionError(f"the channel is stuck: {self.settled}")
        subject, data = self._waiting[0]
        return SimpleNamespace(
            subject=subject,
            data=data,
            ack=self._settle("ack"),
            term=self._settle("term"),
            nak=self._settle("nak"),
            metadata=SimpleNamespace(num_delivered=1, sequence=SimpleNamespace(stream=self._seq)),
        )

    def _settle(self, outcome: str):
        async def settle(delay: float | None = None) -> None:
            self.settled.append(outcome)
            if outcome != "nak":
                self._waiting.popleft()
                self._seq += 1
                if not self._waiting:
                    self.stop.set()

        return settle


class _Commands:
    def __init__(self) -> None:
        self.received: list[bytes] = []

    async def process(self, delivery):
        self.received.append(delivery.data)
        await delivery.ack()
        return SimpleNamespace(status=SimpleNamespace(value="applied"), reason_code=None)


def _sent(policy: VerifiedRunnerSafetyPolicy) -> tuple[str, bytes]:
    return policy.exact_subject, policy.exact_signed_envelope_bytes


async def _consume(store: object, *messages: tuple[str, bytes], notified: list | None = None):
    channel, commands = _Channel(*messages), _Commands()

    async def notify(trading_mode: str) -> None:
        if notified is not None:
            notified.append(trading_mode)

    consumer = RunnerControlConsumerV1(
        command_runtime=commands,
        policy_authenticator=_policy_authenticator(KEY),
        state_store=store,
        on_policy_committed=notify,
    )
    await consumer.run(
        client=_PolicyClient(),
        subscription=channel,
        stop=channel.stop,
    )
    return channel.settled, commands.received


COMMANDS = [("crucible.runner.command.v1.pause", b"pause"), ("crucible.runner.command.v1", b"stop")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("recorded", "arriving", "settled", "adopted"),
    [
        (2, _policy(1), "ack", False),
        (1, _policy(3), "ack", True),
        (2, _policy(2), "ack", True),
        (2, _policy(2, max_total="501"), "term", False),
        (2, _policy(3, settlement_currency="USD"), "term", False),
    ],
    ids=["late", "early", "again", "other contents", "other currency"],
)
async def test_no_policy_keeps_a_pause_or_a_stop_from_arriving(
    store, recorded, arriving, settled, adopted
):
    await store.record_verified_runner_safety_policy(_policy(recorded))
    notified: list[str] = []
    outcome, commands = await _consume(store, _sent(arriving), *COMMANDS, notified=notified)
    assert outcome == [settled, "ack", "ack"]
    assert commands == [b"pause", b"stop"]
    assert notified == (["sandbox"] if adopted else [])


@pytest.mark.asyncio
async def test_revisions_out_of_order_settle_on_the_latest(store):
    outcome, commands = await _consume(
        store, _sent(_policy(3)), _sent(_policy(1)), _sent(_policy(2)), *COMMANDS
    )
    assert outcome == ["ack"] * 5
    assert commands == [b"pause", b"stop"]
    assert await _recorded_revision(store) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["signature", "key", "tenant", "runner", "mode"])
async def test_a_later_policy_is_still_refused_without_the_right_signature_and_scope(store, case):
    await store.record_verified_runner_safety_policy(_policy(1))
    subject, data = _sent(_policy(4, max_total="100000"))
    if case == "signature":
        envelope = json.loads(data)
        envelope["signature"] = json.loads(_sent(_policy(3))[1])["signature"]
        data = json.dumps(envelope, separators=(",", ":")).encode()
    elif case == "key":
        forged = _verified_policy(
            Ed25519PrivateKey.generate(),
            revision=4,
            previous=_prior(_policy(3)),
            expires_at=EXPIRY,
        )
        subject, data = _sent(forged)
    elif case == "tenant":
        subject, data = _sent(_policy(4, tenant_id="other", previous=_prior(_policy(3))))
    elif case == "runner":
        other = UUID("10000000-0000-4000-8000-000000000099")
        subject, data = _sent(_policy(4, runner_id=other, previous=_prior(_policy(3))))
    else:
        subject = subject.replace(".sandbox", ".live")
    outcome, commands = await _consume(store, (subject, data), *COMMANDS)
    assert outcome == ["term", "ack", "ack"]
    assert commands == [b"pause", b"stop"]
    assert await _recorded_revision(store) == 1
    _open_risk(store, "order", 1)


@pytest.mark.asyncio
async def test_a_policy_the_store_will_never_take_is_not_put_back(tmp_path):
    foreign = _store(tmp_path / "foreign.sqlite3", tenant_id="other")
    outcome, commands = await _consume(foreign, _sent(_policy(1)), *COMMANDS)
    assert outcome == ["term", "ack", "ack"]
    assert commands == [b"pause", b"stop"]


@pytest.mark.asyncio
async def test_a_policy_is_put_back_while_the_store_fails(store):
    class Failing:
        failures = 2

        async def record_verified_runner_safety_policy(self, verified):
            if self.failures:
                self.failures -= 1
                raise OSError("disk")
            return await store.record_verified_runner_safety_policy(verified)

    outcome, commands = await _consume(Failing(), _sent(_policy(1)), *COMMANDS)
    assert outcome == ["nak", "nak", "ack", "ack", "ack"]
    assert commands == [b"pause", b"stop"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("recorded", "current", "level", "event"),
    [
        (None, _policy(2), "warning", "runner_safety_policy_revisions_missed"),
        (1, _policy(3), "warning", "runner_safety_policy_revisions_missed"),
        (3, _policy(1), "info", "runner_safety_policy_superseded"),
        (1, _policy(1, max_total="501"), "error", "runner_safety_policy_conflict"),
        (None, _policy(1), None, None),
        (1, _policy(2), None, None),
        (1, _policy(1), None, None),
    ],
)
async def test_a_runner_starts_whatever_the_current_policy_is(
    store, recorded, current, level, event
):
    if recorded:
        await store.record_verified_runner_safety_policy(_policy(recorded))

    class Authority:
        async def resolve_current(self, _trading_mode):
            return current

    with capture_logs() as logs:
        await _synchronize_runner_safety_policies(
            authority=Authority(), state_store=store, trading_modes=["sandbox"]
        )
    said = [(row["log_level"], row["event"]) for row in logs]
    assert said == ([(level, event)] if event else [])
    if event:
        assert logs[0]["revision"] == current.policy.revision
        assert logs[0]["recorded_revision"] == recorded


def test_the_policies_here_are_in_force() -> None:
    policy = _policy(1).policy
    assert policy.effective_at < datetime.now(UTC) < policy.expires_at
