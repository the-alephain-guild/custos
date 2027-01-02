"""Durable runner-level reservation lifecycle."""

from __future__ import annotations

from contextlib import nullcontext
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from custos.core.execution_reservation_store import PlatformReservationStore
from custos.core.fallback_breaker import FallbackBreaker, FallbackBreakerConfig
from custos.core.order_reservation_boundary import RunnerReservationBoundary
from custos.core.runner_fact import (
    OrderReservationRebuildEntry,
    RunnerFactIdentity,
    RunnerFactOutbox,
    RunnerPostTradeRiskBreach,
    RunnerStateAuthorityError,
    RunnerStateStore,
)

TENANT_ID = "acme"
RUNNER_ID = UUID("10000000-0000-4000-8000-000000000001")
POLICY_ID = UUID("20000000-0000-4000-8000-000000000001")
INSTANCE_A = UUID("30000000-0000-4000-8000-000000000001")
INSTANCE_B = UUID("30000000-0000-4000-8000-000000000002")
SPEC_ID = UUID("40000000-0000-4000-8000-000000000001")


def _store(path: Path, *, seed_policy: bool = True) -> RunnerStateStore:
    outbox = RunnerFactOutbox(path)
    store = RunnerStateStore(
        outbox=outbox,
        identity=RunnerFactIdentity(Ed25519PrivateKey.generate(), "reservation-test-key"),
        tenant_id=TENANT_ID,
        runner_id=RUNNER_ID,
        authority_resolver=lambda _verified: pytest.fail("not used"),
    )
    with outbox._connect() as connection:
        for instance_id in (INSTANCE_A, INSTANCE_B):
            connection.execute(
                """
                INSERT OR IGNORE INTO desired_deployments (
                    deployment_instance_id, tenant_id, trading_mode, runner_id,
                    deployment_spec_id, deployment_spec_digest, generation,
                    command_event_id, exact_subject, command_fingerprint,
                    verified_event_bytes_digest, signer_key_id, signature_profile,
                    verification_receipt, canonical_command, exact_event_bytes,
                    desired_status, quarantine_reason, updated_at_ns
                ) VALUES (?, ?, 'sandbox', ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', NULL, 1)
                """,
                (
                    str(instance_id),
                    TENANT_ID,
                    str(RUNNER_ID),
                    str(SPEC_ID),
                    "a" * 64,
                    f"command-{instance_id}",
                    f"subject-{instance_id}",
                    "b" * 64,
                    "c" * 64,
                    "command-key",
                    "test",
                    "{}",
                    "{}",
                    b"{}",
                ),
            )
        if not seed_policy:
            return store
        connection.execute(
            """
            INSERT OR IGNORE INTO runner_cap_policy (
                policy_id, policy_revision, policy_digest,
                tenant_scope, trading_mode, runner_id, previous_policy_id,
                previous_policy_revision, previous_policy_digest,
                settlement_currency, max_order_notional, max_notional,
                effective_at_ns, expires_at_ns, policy_status, signer_key_id,
                signature_profile, exact_subject, fingerprint,
                verified_event_bytes_digest, exact_event_bytes, signed_policy,
                policy_json, consumed_at_ns
            ) VALUES (
                ?, 1, ?, ?, 'sandbox', ?, NULL, NULL, NULL,
                'USDT', '100', '150', 1, 4102444800000000000, 'active',
                'policy-key', 'test', 'policy.subject', ?, ?, ?, ?, '{}', 1
            )
            """,
            (
                str(POLICY_ID),
                "d" * 64,
                TENANT_ID,
                str(RUNNER_ID),
                "e" * 64,
                "f" * 64,
                b"{}",
                b"{}",
            ),
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO runner_cap_policy_head (
                tenant_scope, trading_mode, runner_id, policy_id,
                policy_revision, policy_digest, updated_at_ns
            ) VALUES (?, 'sandbox', ?, ?, 1, ?, 1)
            """,
            (TENANT_ID, str(RUNNER_ID), str(POLICY_ID), "d" * 64),
        )
    return store


def test_synchronous_engine_callback_api_commits_the_reservation_lifecycle(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path / "runner-sync-state.sqlite3")

    assert not store.has_order_reservation_sync(INSTANCE_A, "order-sync")
    reserved = store.reserve_order_notional_sync(
        event_id="reserve-sync",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-sync",
        policy_id=POLICY_ID,
        requested_notional=Decimal("25"),
    )
    filled = store.record_order_fill_sync(
        event_id="fill-sync",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-sync",
        fill_notional=Decimal("10"),
        fill_quantity=Decimal("10"),
    )
    released = store.release_order_reservation_sync(
        event_id="reject-sync",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-sync",
        reason="rejected",
    )

    assert reserved.state == "reserved"
    assert store.has_order_reservation_sync(INSTANCE_A, "order-sync")
    assert filled.filled_exposure == Decimal("10")
    assert released.state == "filled"
    assert released.reserved_notional == Decimal("0")


def test_an_executed_fill_is_recorded_after_the_policy_expires(tmp_path, monkeypatch):
    store = _store(tmp_path / "late-fill.sqlite3")
    store.reserve_order_notional_sync(
        event_id="reserve-before-expiry",
        deployment_instance_id=INSTANCE_A,
        client_order_id="late-entry",
        policy_id=POLICY_ID,
        requested_notional=Decimal("90"),
    )
    monkeypatch.setattr("custos.core.runner_fact.time.time_ns", lambda: 4102444800000000001)
    fill = store.record_order_fill_sync(
        event_id="executed-after-expiry",
        deployment_instance_id=INSTANCE_A,
        client_order_id="late-entry",
        fill_notional=Decimal("95"),
        fill_quantity=Decimal("1"),
        leaves_quantity=Decimal("0"),
    )
    assert fill.reserved_notional == 0
    assert fill.filled_exposure == Decimal("95")
    assert store.load_order_reservation_sync(INSTANCE_A, "late-entry") == fill
    assert (
        store.record_order_fill_sync(
            event_id="executed-after-expiry",
            deployment_instance_id=INSTANCE_A,
            client_order_id="late-entry",
            fill_notional=Decimal("95"),
            fill_quantity=Decimal("1"),
            leaves_quantity=Decimal("0"),
        )
        == fill
    )
    with pytest.raises(RunnerStateAuthorityError, match="current effective"):
        store.reserve_order_notional_sync(
            event_id="new-after-expiry",
            deployment_instance_id=INSTANCE_A,
            client_order_id="new-entry",
            policy_id=POLICY_ID,
            requested_notional=Decimal("1"),
        )


@pytest.mark.parametrize("status", ["revoked", "expired"])
@pytest.mark.parametrize("notional", ["95", "120"])
async def test_signed_policy_termination_cannot_discard_an_executed_fill(
    tmp_path, status, notional
):
    from tests.test_runner_policy_runtime import _prior, _verified_policy

    path = tmp_path / "terminated-policy-fill.sqlite3"
    store = _store(path, seed_policy=False)
    signer = Ed25519PrivateKey.generate()
    first = _verified_policy(signer, expires_at="2100-01-01T00:00:00Z")
    await store.record_verified_runner_safety_policy(first)
    store.reserve_order_notional_sync(
        event_id="reserve-active",
        deployment_instance_id=INSTANCE_A,
        client_order_id="pending-entry",
        policy_id=first.policy.policy_id,
        requested_notional=Decimal("90"),
    )
    terminated = _verified_policy(
        signer,
        revision=2,
        previous=_prior(first),
        status=status,
        expires_at="2100-01-01T00:00:00Z",
        actor_assertion_jti=None if status == "expired" else "30000000-0000-4000-8000-000000000003",
    )
    await store.record_verified_runner_safety_policy(terminated)
    context = pytest.raises(RunnerPostTradeRiskBreach) if notional == "120" else nullcontext()
    with context:
        store.record_order_fill_sync(
            event_id="late-fill",
            deployment_instance_id=INSTANCE_A,
            client_order_id="pending-entry",
            fill_notional=Decimal(notional),
            fill_quantity=Decimal("1"),
            leaves_quantity=Decimal("0"),
        )
    reopened = _store(path, seed_policy=False)
    fill = reopened.load_order_reservation_sync(INSTANCE_A, "pending-entry")
    assert fill.filled_exposure == Decimal(notional)
    assert fill.reserved_notional == 0
    assert (
        reopened.record_order_fill_sync(
            event_id="late-fill",
            deployment_instance_id=INSTANCE_A,
            client_order_id="pending-entry",
            fill_notional=Decimal(notional),
            fill_quantity=Decimal("1"),
            leaves_quantity=Decimal("0"),
        )
        == fill
    )
    with pytest.raises(RunnerStateAuthorityError):
        reopened.reserve_order_notional_sync(
            event_id="after-termination",
            deployment_instance_id=INSTANCE_A,
            client_order_id="blocked",
            policy_id=terminated.policy.policy_id,
            requested_notional=Decimal("1"),
        )
    resumed = _verified_policy(
        signer, revision=3, previous=_prior(terminated), expires_at="2100-01-01T00:00:00Z"
    )
    await reopened.record_verified_runner_safety_policy(resumed)
    assert (
        await reopened.load_runner_exposure(resumed.policy.policy_id)
    ).total_exposure == Decimal(notional)
    if notional == "120":
        with pytest.raises(RunnerStateAuthorityError, match="risk latch"):
            reopened.reserve_order_notional_sync(
                event_id="after-renewal",
                deployment_instance_id=INSTANCE_A,
                client_order_id="still-blocked",
                policy_id=resumed.policy.policy_id,
                requested_notional=Decimal("1"),
            )


@pytest.mark.asyncio
async def test_policy_rollover_keeps_prior_exposure_in_runner_scope(tmp_path: Path) -> None:
    store = _store(tmp_path / "runner-policy-rollover.sqlite3")
    store.reserve_order_notional_sync(
        event_id="old-reserve",
        deployment_instance_id=INSTANCE_A,
        client_order_id="old-entry",
        policy_id=POLICY_ID,
        requested_notional=Decimal("100"),
    )
    store.record_order_fill_sync(
        event_id="old-fill",
        deployment_instance_id=INSTANCE_A,
        client_order_id="old-entry",
        fill_notional=Decimal("100"),
        fill_quantity=Decimal("1"),
    )
    new_policy_id = UUID("20000000-0000-4000-8000-000000000002")
    with store._outbox._connect() as connection:
        connection.execute(
            """
            INSERT INTO runner_cap_policy (
                policy_id, policy_revision, policy_digest,
                tenant_scope, trading_mode, runner_id, previous_policy_id,
                previous_policy_revision, previous_policy_digest,
                settlement_currency, max_order_notional, max_notional,
                effective_at_ns, expires_at_ns, policy_status, signer_key_id,
                signature_profile, exact_subject, fingerprint,
                verified_event_bytes_digest, exact_event_bytes, signed_policy,
                policy_json, consumed_at_ns
            ) SELECT ?, 2, ?, tenant_scope, trading_mode, runner_id, policy_id,
                     1, policy_digest, settlement_currency, max_order_notional,
                     max_notional, effective_at_ns, expires_at_ns, policy_status,
                     signer_key_id, signature_profile, exact_subject, ?, ?,
                     exact_event_bytes, signed_policy, policy_json, 2
              FROM runner_cap_policy WHERE policy_id = ?
            """,
            (str(new_policy_id), "1" * 64, "2" * 64, "3" * 64, str(POLICY_ID)),
        )
        connection.execute(
            """
            UPDATE runner_cap_policy_head
            SET policy_id = ?, policy_revision = 2, policy_digest = ?, updated_at_ns = 2
            WHERE tenant_scope = ? AND trading_mode = 'sandbox' AND runner_id = ?
            """,
            (str(new_policy_id), "1" * 64, TENANT_ID, str(RUNNER_ID)),
        )

    exposure = await store.load_runner_exposure(new_policy_id)
    assert exposure.open_exposure == Decimal("100")
    assert exposure.total_exposure == Decimal("100")
    with pytest.raises(RunnerStateAuthorityError, match="aggregate cap"):
        store.reserve_order_notional_sync(
            event_id="new-reserve",
            deployment_instance_id=INSTANCE_A,
            client_order_id="new-entry",
            policy_id=new_policy_id,
            requested_notional=Decimal("100"),
        )

    rebuilt = await store.rebuild_runner_exposure(
        event_id="rollover-rebuild",
        policy_id=new_policy_id,
        open_exposure=Decimal("100"),
        active_reservations=(),
        source_digest="4" * 64,
    )
    assert rebuilt.open_exposure == Decimal("100")
    assert rebuilt.total_exposure == Decimal("100")


def test_market_fill_can_settle_above_quote_reservation_within_signed_caps(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path / "runner-market-fill-state.sqlite3")
    store.reserve_order_notional_sync(
        event_id="reserve-market",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-market",
        policy_id=POLICY_ID,
        requested_notional=Decimal("90"),
    )

    filled = store.record_order_fill_sync(
        event_id="fill-market",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-market",
        fill_notional=Decimal("95"),
        fill_quantity=Decimal("95"),
    )

    assert (filled.reserved_notional, filled.filled_exposure, filled.state) == (
        Decimal("0"),
        Decimal("95"),
        "filled",
    )


@pytest.mark.asyncio
async def test_executed_overlimit_fill_is_durable_and_latches_future_risk(
    tmp_path: Path,
) -> None:
    database = tmp_path / "runner-overlimit-fill.sqlite3"
    store = _store(database)
    store.reserve_order_notional_sync(
        event_id="reserve-overlimit",
        deployment_instance_id=INSTANCE_A,
        client_order_id="overlimit-entry",
        policy_id=POLICY_ID,
        requested_notional=Decimal("90"),
    )

    with pytest.raises(RunnerPostTradeRiskBreach, match="per-order"):
        store.record_order_fill_sync(
            event_id="fill-overlimit",
            deployment_instance_id=INSTANCE_A,
            client_order_id="overlimit-entry",
            fill_notional=Decimal("120"),
            fill_quantity=Decimal("1"),
        )

    reopened = _store(database)
    recorded = reopened.load_order_reservation_sync(INSTANCE_A, "overlimit-entry")
    exposure = await reopened.load_runner_exposure(POLICY_ID)
    assert (recorded.reserved_notional, recorded.filled_exposure, recorded.filled_quantity) == (
        Decimal("0"),
        Decimal("120"),
        Decimal("1"),
    )
    assert exposure.total_exposure == Decimal("120")
    with pytest.raises(RunnerStateAuthorityError, match="risk latch"):
        reopened.reserve_order_notional_sync(
            event_id="reserve-after-breach",
            deployment_instance_id=INSTANCE_A,
            client_order_id="blocked-entry",
            policy_id=POLICY_ID,
            requested_notional=Decimal("1"),
        )

    replay = reopened.record_order_fill_sync(
        event_id="fill-overlimit",
        deployment_instance_id=INSTANCE_A,
        client_order_id="overlimit-entry",
        fill_notional=Decimal("120"),
        fill_quantity=Decimal("1"),
    )
    assert replay.filled_exposure == Decimal("120")
    assert (await reopened.load_runner_exposure(POLICY_ID)).total_exposure == Decimal("120")

    await reopened.rebuild_runner_exposure(
        event_id="trusted-overlimit-rebuild",
        policy_id=POLICY_ID,
        open_exposure=Decimal("120"),
        active_reservations=(),
        source_digest="9" * 64,
    )
    allowed = reopened.reserve_order_notional_sync(
        event_id="reserve-after-rebuild",
        deployment_instance_id=INSTANCE_A,
        client_order_id="allowed-entry",
        policy_id=POLICY_ID,
        requested_notional=Decimal("20"),
    )
    assert allowed.reserved_notional == Decimal("20")


def test_an_executed_overlimit_fill_is_recorded_and_held_by_the_store_not_the_breaker(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path / "runner-overlimit-boundary.sqlite3")
    store.reserve_order_notional_sync(
        event_id="reserve-boundary-overlimit",
        deployment_instance_id=INSTANCE_A,
        client_order_id="boundary-overlimit",
        policy_id=POLICY_ID,
        requested_notional=Decimal("90"),
    )
    breaker = FallbackBreaker(
        FallbackBreakerConfig(
            max_notional=Decimal("150"),
            max_drawdown_pct=Decimal("10"),
        )
    )

    class Semantics:
        @staticmethod
        def event_is_risk_reducing(_event) -> bool:
            return False

        @staticmethod
        def event_exposure_source_order_id(_event):
            return None

        @staticmethod
        def event_position_id(_event):
            return None

        @staticmethod
        def event_instrument_id(_event):
            return None

        @staticmethod
        def event_side(_event):
            return None

        @staticmethod
        def fill_notional(_event) -> Decimal:
            return Decimal("120")

        @staticmethod
        def fill_quantity(_event) -> Decimal:
            return Decimal("1")

        @staticmethod
        def fill_leaves_quantity(_event) -> Decimal:
            return Decimal("0")

    class OrderFilled:
        client_order_id = "boundary-overlimit"
        event_id = "boundary-fill-overlimit"

    boundary = RunnerReservationBoundary(
        store=PlatformReservationStore(store, deployment_instance_id=INSTANCE_A),
        runtime_id=INSTANCE_A,
        policy_id=POLICY_ID,
        fallback_breaker=breaker,
        trading_mode="sandbox",
        semantics=Semantics(),
    )

    boundary.on_order_event(OrderFilled())

    # Only an operator lifts a breaker; what the store holds ends when the books are back.
    assert breaker.frozen is False
    recorded = store.load_order_reservation_sync(INSTANCE_A, "boundary-overlimit")
    assert recorded.filled_exposure == Decimal("120")
    assert recorded.filled_quantity == Decimal("1")
    for instance in (INSTANCE_A, INSTANCE_B):
        with pytest.raises(RunnerStateAuthorityError, match="per-order_fill_cap_exceeded"):
            store.reserve_order_notional_sync(
                event_id=f"reserve-next-{instance}",
                deployment_instance_id=instance,
                client_order_id="next",
                policy_id=POLICY_ID,
                requested_notional=Decimal("1"),
            )


@pytest.mark.asyncio
async def test_profitable_full_close_releases_entry_cost_basis_by_quantity(
    tmp_path: Path,
) -> None:
    """Exit-price movement must not turn a flat venue position into a state error."""

    store = _store(tmp_path / "runner-profitable-close-state.sqlite3")
    store.reserve_order_notional_sync(
        event_id="reserve-profitable-close",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-profitable-close",
        policy_id=POLICY_ID,
        requested_notional=Decimal("44.18442"),
    )
    filled = store.record_order_fill_sync(
        event_id="fill-profitable-close",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-profitable-close",
        fill_notional=Decimal("44.18442"),
        fill_quantity=Decimal("0.007"),
    )

    closed = store.record_position_reduction_sync(
        event_id="close-profitable-close",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-profitable-close",
        reduction_notional=Decimal("44.20206"),
        reduction_quantity=Decimal("0.007"),
    )
    exposure = await store.load_runner_exposure(POLICY_ID)

    assert filled.filled_quantity == Decimal("0.007")
    assert (closed.filled_quantity, closed.filled_exposure, closed.state) == (
        Decimal("0"),
        Decimal("0"),
        "closed",
    )
    assert exposure.open_exposure == Decimal("0")


@pytest.mark.asyncio
async def test_partial_close_releases_proportional_entry_cost_basis(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path / "runner-partial-close-cost-basis.sqlite3")
    await store.reserve_order_notional(
        event_id="reserve-partial-close",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-partial-close",
        policy_id=POLICY_ID,
        requested_notional=Decimal("80"),
    )
    await store.record_order_fill(
        event_id="fill-partial-close",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-partial-close",
        fill_notional=Decimal("80"),
        fill_quantity=Decimal("8"),
    )

    reduced = await store.record_position_reduction(
        event_id="reduce-partial-close",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-partial-close",
        reduction_notional=Decimal("26"),
        reduction_quantity=Decimal("2"),
    )
    exposure = await store.load_runner_exposure(POLICY_ID)

    assert (reduced.filled_quantity, reduced.filled_exposure, reduced.state) == (
        Decimal("6"),
        Decimal("60"),
        "filled",
    )
    assert exposure.open_exposure == Decimal("60")


@pytest.mark.asyncio
async def test_position_reduction_consumes_all_entry_lots_fifo(tmp_path: Path) -> None:
    store = _store(tmp_path / "runner-position-lots.sqlite3")
    for index, order_id in enumerate(("entry-1", "entry-2"), start=1):
        store.reserve_order_notional_sync(
            event_id=f"reserve-{index}",
            deployment_instance_id=INSTANCE_A,
            client_order_id=order_id,
            policy_id=POLICY_ID,
            requested_notional=Decimal("50"),
        )
        store.record_order_fill_sync(
            event_id=f"fill-{index}",
            deployment_instance_id=INSTANCE_A,
            client_order_id=order_id,
            fill_notional=Decimal("50"),
            fill_quantity=Decimal("1"),
            position_id="position-1",
            instrument_id="BTCUSDT-PERP.BINANCE",
            side="buy",
        )

    store.record_position_reduction_fifo_sync(
        event_id="close-position-1",
        deployment_instance_id=INSTANCE_A,
        position_id="position-1",
        reduction_notional=Decimal("100"),
        reduction_quantity=Decimal("2"),
    )
    reopened = _store(tmp_path / "runner-position-lots.sqlite3")
    exposure = await reopened.load_runner_exposure(POLICY_ID)

    assert exposure.open_exposure == Decimal("0")
    assert reopened.load_order_reservation_sync(INSTANCE_A, "entry-1").state == "closed"
    assert reopened.load_order_reservation_sync(INSTANCE_A, "entry-2").state == "closed"


@pytest.mark.asyncio
async def test_position_reversal_closes_fifo_lots_and_records_only_new_side(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path / "runner-position-reversal.sqlite3")
    store.reserve_order_notional_sync(
        event_id="reserve-long",
        deployment_instance_id=INSTANCE_A,
        client_order_id="long-entry",
        policy_id=POLICY_ID,
        requested_notional=Decimal("50"),
    )
    store.record_order_fill_sync(
        event_id="fill-long",
        deployment_instance_id=INSTANCE_A,
        client_order_id="long-entry",
        fill_notional=Decimal("50"),
        fill_quantity=Decimal("2"),
        position_id="position-reverse",
        instrument_id="BTCUSDT-PERP.BINANCE",
        side="buy",
    )
    store.reserve_order_notional_sync(
        event_id="reserve-reversal",
        deployment_instance_id=INSTANCE_A,
        client_order_id="short-reversal",
        policy_id=POLICY_ID,
        requested_notional=Decimal("75"),
    )

    reversed_position = store.record_order_fill_sync(
        event_id="fill-reversal",
        deployment_instance_id=INSTANCE_A,
        client_order_id="short-reversal",
        fill_notional=Decimal("75"),
        fill_quantity=Decimal("3"),
        position_id="position-reverse",
        instrument_id="BTCUSDT-PERP.BINANCE",
        side="sell",
    )
    exposure = await store.load_runner_exposure(POLICY_ID)

    assert store.load_order_reservation_sync(INSTANCE_A, "long-entry").state == "closed"
    assert reversed_position.filled_quantity == Decimal("1")
    assert reversed_position.filled_exposure == Decimal("25")
    assert exposure.open_exposure == Decimal("25")
    assert exposure.total_exposure == Decimal("25")


def test_multiple_partial_fills_accumulate_without_dropping_the_source_reservation(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path / "runner-partial-fill-state.sqlite3")
    store.reserve_order_notional_sync(
        event_id="reserve-partial",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-partial",
        policy_id=POLICY_ID,
        requested_notional=Decimal("70"),
    )

    first = store.record_order_fill_sync(
        event_id="fill-partial-1",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-partial",
        fill_notional=Decimal("31"),
        fill_quantity=Decimal("31"),
    )
    second = store.record_order_fill_sync(
        event_id="fill-partial-2",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-partial",
        fill_notional=Decimal("39"),
        fill_quantity=Decimal("39"),
    )

    assert (first.reserved_notional, first.filled_exposure, first.state) == (
        Decimal("39"),
        Decimal("31"),
        "partially_filled",
    )
    assert (second.reserved_notional, second.filled_exposure, second.state) == (
        Decimal("0"),
        Decimal("70"),
        "filled",
    )


@pytest.mark.asyncio
async def test_reserve_is_atomic_runner_wide_idempotent_and_fail_closed(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path / "runner-state.sqlite3")

    first = await store.reserve_order_notional(
        event_id="reserve-a",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-a",
        policy_id=POLICY_ID,
        requested_notional=Decimal("90"),
    )
    replay = await store.reserve_order_notional(
        event_id="reserve-a",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-a",
        policy_id=POLICY_ID,
        requested_notional=Decimal("90"),
    )

    assert first == replay
    assert first.reserved_notional == Decimal("90")
    assert first.state == "reserved"
    with pytest.raises(RunnerStateAuthorityError, match="idempotency"):
        await store.reserve_order_notional(
            event_id="reserve-a",
            deployment_instance_id=INSTANCE_A,
            client_order_id="order-a",
            policy_id=POLICY_ID,
            requested_notional=Decimal("91"),
        )
    with pytest.raises(RunnerStateAuthorityError, match="per-order"):
        await store.reserve_order_notional(
            event_id="reserve-over-order",
            deployment_instance_id=INSTANCE_B,
            client_order_id="order-over-order",
            policy_id=POLICY_ID,
            requested_notional=Decimal("101"),
        )
    with pytest.raises(RunnerStateAuthorityError, match="runner aggregate"):
        await store.reserve_order_notional(
            event_id="reserve-over-runner",
            deployment_instance_id=INSTANCE_B,
            client_order_id="order-over-runner",
            policy_id=POLICY_ID,
            requested_notional=Decimal("61"),
        )


@pytest.mark.asyncio
async def test_fill_replace_cancel_and_close_preserve_exposure_invariants(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path / "runner-state.sqlite3")
    await store.reserve_order_notional(
        event_id="reserve",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-a",
        policy_id=POLICY_ID,
        requested_notional=Decimal("100"),
    )

    partial = await store.record_order_fill(
        event_id="fill-1",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-a",
        fill_notional=Decimal("40"),
        fill_quantity=Decimal("40"),
    )
    replaced = await store.replace_order_reservation(
        event_id="replace-1",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-a",
        new_reserved_notional=Decimal("30"),
    )
    canceled = await store.release_order_reservation(
        event_id="cancel-1",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-a",
        reason="canceled",
    )
    reduced = await store.record_position_reduction(
        event_id="close-1",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-a",
        reduction_notional=Decimal("15"),
        reduction_quantity=Decimal("15"),
    )
    closed = await store.record_position_reduction(
        event_id="close-2",
        deployment_instance_id=INSTANCE_A,
        client_order_id="order-a",
        reduction_notional=Decimal("25"),
        reduction_quantity=Decimal("25"),
    )
    exposure = await store.load_runner_exposure(POLICY_ID)

    assert (partial.reserved_notional, partial.filled_exposure, partial.state) == (
        Decimal("60"),
        Decimal("40"),
        "partially_filled",
    )
    assert (replaced.reserved_notional, replaced.filled_exposure) == (
        Decimal("30"),
        Decimal("40"),
    )
    assert (canceled.reserved_notional, canceled.state) == (Decimal("0"), "filled")
    assert (reduced.filled_exposure, reduced.state) == (Decimal("25"), "filled")
    assert (closed.filled_exposure, closed.state) == (Decimal("0"), "closed")
    assert exposure.open_exposure == Decimal("0")
    assert exposure.reserved_notional == Decimal("0")
    assert exposure.total_exposure == Decimal("0")


@pytest.mark.asyncio
async def test_restart_rebuild_reconciles_trusted_open_exposure_and_reservations(
    tmp_path: Path,
) -> None:
    database = tmp_path / "runner-state.sqlite3"
    store = _store(database)
    await store.reserve_order_notional(
        event_id="reserve-stale",
        deployment_instance_id=INSTANCE_A,
        client_order_id="stale-order",
        policy_id=POLICY_ID,
        requested_notional=Decimal("80"),
    )

    rebuilt = await store.rebuild_runner_exposure(
        event_id="rebuild-1",
        policy_id=POLICY_ID,
        open_exposure=Decimal("75"),
        active_reservations=(
            OrderReservationRebuildEntry(
                deployment_instance_id=INSTANCE_B,
                client_order_id="live-order",
                reserved_notional=Decimal("20"),
            ),
        ),
        source_digest="1" * 64,
    )
    replay = await _store(database).rebuild_runner_exposure(
        event_id="rebuild-1",
        policy_id=POLICY_ID,
        open_exposure=Decimal("75"),
        active_reservations=(
            OrderReservationRebuildEntry(
                deployment_instance_id=INSTANCE_B,
                client_order_id="live-order",
                reserved_notional=Decimal("20"),
            ),
        ),
        source_digest="1" * 64,
    )

    assert rebuilt == replay
    assert rebuilt.open_exposure == Decimal("75")
    assert rebuilt.reserved_notional == Decimal("20")
    assert rebuilt.total_exposure == Decimal("95")
    assert rebuilt.source_digest == "1" * 64
    stale = await store.load_order_reservation(INSTANCE_A, "stale-order")
    assert stale.state == "released"
    assert stale.reserved_notional == Decimal("0")


def test_what_the_cap_does_about_orders_nobody_has_answered(tmp_path: Path) -> None:
    """Every order sent takes room from the runner's cap, answered or not, so repeating one
    stops where the cap ends: with a cap of 150 and orders of 40, at three times the size.

    A rejection gives the room back. The one the engine writes down when it stops waiting is
    a rejection like any other here, whatever the venue did with the order -- which is why
    the host holds new exposure on it (``custos.engines.nautilus.order_watch``)."""

    class Semantics:
        @staticmethod
        def order_reduces_exposure(_order) -> bool:
            return False

    class OrderRejected:
        def __init__(self, order_id: str) -> None:
            self.client_order_id = order_id
            self.event_id = f"rejected-{order_id}"
            self.reason = "INFLIGHT_TIMEOUT"

    store = PlatformReservationStore(
        _store(tmp_path / "unanswered.sqlite3"), deployment_instance_id=INSTANCE_A
    )

    def send(index: int) -> bool:
        try:
            store.reserve_order_notional_sync(
                event_id=f"reserve-{index}",
                runtime_id=INSTANCE_A,
                client_order_id=f"entry-{index}",
                policy_id=POLICY_ID,
                requested_notional=Decimal("40"),
            )
        except RunnerStateAuthorityError:
            return False
        return True

    assert [send(index) for index in range(10)] == [True] * 3 + [False] * 7

    boundary = RunnerReservationBoundary(
        store=store,
        runtime_id=INSTANCE_A,
        policy_id=POLICY_ID,
        fallback_breaker=FallbackBreaker(
            FallbackBreakerConfig(max_drawdown_pct=Decimal("10"), max_notional=Decimal("150"))
        ),
        trading_mode="sandbox",
        semantics=Semantics(),
    )
    boundary.on_order_event(OrderRejected("entry-0"))
    assert [send(index) for index in (10, 11)] == [True, False]
