"""Shared doubles for a released node whose signed command is replaced while it runs.

The signed lane is real throughout: the store, the opening gate, the process lease and
the release are the ones ``tests/test_opening_release_ack_transaction.py`` builds. Only
the NautilusTrader cache is a double, so a case can say exactly what rests and what is
held; the semantics reading it is the production one.
"""

from __future__ import annotations

import time
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

from custos.core.execution_reservation_store import PlatformReservationStore
from custos.core.fallback_breaker import FallbackBreaker, FallbackBreakerConfig
from custos.core.order_reservation_boundary import RunnerReservationBoundary
from custos.core.runner_command_intake import VerifiedRunnerCommand
from tests.test_runner_fact_store import _verified_command

INSTRUMENT = "BTCUSDT-PERP.BINANCE"
OTHER_INSTRUMENT = "ETHUSDT-PERP.BINANCE"
STRATEGY = "STRATEGY-001"
POLICY_ID = UUID("22222222-2222-4222-8222-222222222222")


def signed_successor(generation=2, lifecycle="stopped", *, spec_change=False):
    """A later signed command for the instance the opening fixture released.

    The deployment spec is the fixture's own unless ``spec_change`` asks for another
    one, which a platform never sends for the same instance."""
    from custos.contracts.deployment import canonical_deployment_spec_digest

    def mutate(event):
        payload = event["payload"]
        payload["deployment_spec"]["execution_config"]["connector"] = "binance"
        if spec_change:
            payload["deployment_spec"]["execution_config"]["strategy_config"] = {"period": 11}
        payload["deployment_spec_digest"] = canonical_deployment_spec_digest(
            payload["deployment_spec"]
        )
        event["event_id"] = str(uuid4())
        payload["generation"] = event["aggregate_version"] = generation
        payload["lifecycle_state"] = lifecycle

    return _verified_command(mutate_event=mutate)[2]


async def record(store, verified) -> None:
    await store.record_desired_command(
        command=verified.command,
        command_fingerprint=verified.command_fingerprint,
        verification_receipt=verified.verification_receipt,
    )


async def apply(store, verified, *, delivery_id: str) -> None:
    """Commit a non-stop command as applied through the production outcome path."""
    await store.record_in_progress_lease(
        delivery_id=delivery_id,
        verified=verified,
        lease_until_ns=time.time_ns() + 60_000_000_000,
    )
    await store.commit_applied_and_enqueue_lifecycle(
        delivery_id=delivery_id,
        verified=verified,
        engine_handle="node" if verified.command.lifecycle_state == "running" else None,
        observed_status=str(verified.command.lifecycle_state),
    )


async def current_verified(store, instance) -> VerifiedRunnerCommand:
    desired = await store.load_durable_desired_command(instance)
    return VerifiedRunnerCommand(
        desired.command, desired.command_fingerprint, desired.verification_receipt
    )


def breaker() -> FallbackBreaker:
    return FallbackBreaker(
        FallbackBreakerConfig(max_notional=Decimal("1000"), max_drawdown_pct=Decimal("10"))
    )


class Cache:
    """What NautilusTrader's cache would answer, for the calls the gate makes."""

    def __init__(self, *, account_type=None, position: str | None = "6", long: bool = True):
        from nautilus_trader.model import AccountType

        self.account = (
            None
            if account_type is False
            else SimpleNamespace(account_type=account_type or AccountType.MARGIN)
        )
        self.account_error: Exception | None = None
        self.orders_by_id: dict[str, SimpleNamespace] = {}
        self.positions: list[SimpleNamespace] = []
        if position is not None:
            self.hold(position, long=long)

    def hold(self, quantity: str, *, long: bool = True, instrument: str = INSTRUMENT):
        self.positions.append(
            SimpleNamespace(
                id=f"P-{instrument}",
                instrument_id=instrument,
                strategy_id=STRATEGY,
                is_long=long,
                is_short=not long,
                is_closed=False,
                quantity=Decimal(quantity),
            )
        )

    def rest(self, order: SimpleNamespace) -> SimpleNamespace:
        self.orders_by_id[str(order.client_order_id)] = order
        return order

    def positions_open(self, instrument_id=None):
        return [
            position
            for position in self.positions
            if instrument_id is None or str(position.instrument_id) == str(instrument_id)
        ]

    def orders(self, instrument_id=None):
        return [
            order
            for order in self.orders_by_id.values()
            if instrument_id is None or str(order.instrument_id) == str(instrument_id)
        ]

    def order(self, client_order_id):
        return self.orders_by_id.get(str(client_order_id))

    def account_for_venue(self, _venue):
        if self.account_error is not None:
            raise self.account_error
        return self.account

    @staticmethod
    def instrument(_instrument_id):
        return _LinearInstrument()

    @staticmethod
    def mark_price(_instrument_id):
        return SimpleNamespace(value=Decimal("100"))


class _LinearInstrument:
    """Notional is quantity times price, as for a linear perpetual."""

    @staticmethod
    def make_qty(value):
        return Decimal(str(value))

    @staticmethod
    def make_price(value):
        return Decimal(str(value))

    @staticmethod
    def notional_value(quantity, price):
        return Decimal(str(quantity)) * Decimal(str(price))


class _Event:
    """A NautilusTrader order event; the boundary dispatches on the class name."""

    reconciliation = False

    def __init__(self, client_order_id: str, event_id: str, **fields):
        self.client_order_id = client_order_id
        self.event_id = event_id
        for name, value in fields.items():
            setattr(self, name, value)


class OrderPendingUpdate(_Event):
    pass


class OrderUpdated(_Event):
    pass


class OrderModifyRejected(_Event):
    pass


class OrderCanceled(_Event):
    pass


class OrderFilled(_Event):
    pass


def updated(
    cache,
    client_order_id: str,
    event_id: str,
    *,
    quantity=None,
    price=None,
    trigger=None,
    reconciliation=False,
    apply=True,
):
    """What the venue reports, applied to the cache first as NautilusTrader does."""
    resting = cache.order(client_order_id)
    quantity = Decimal(quantity) if quantity is not None else resting.quantity
    if apply:
        resting.quantity = quantity
        resting.leaves_qty = quantity - resting.filled_qty
        resting.is_pending_update = False
        if price is not None:
            resting.price = Decimal(price)
        if trigger is not None:
            resting.trigger_price = Decimal(trigger)
    event = OrderUpdated(
        client_order_id,
        event_id,
        quantity=quantity,
        price=None if price is None else Decimal(price),
        trigger_price=None if trigger is None else Decimal(trigger),
    )
    event.reconciliation = reconciliation
    return event


def filled(cache, client_order_id: str, event_id: str, quantity: str):
    resting = cache.order(client_order_id)
    resting.filled_qty += Decimal(quantity)
    resting.leaves_qty = resting.quantity - resting.filled_qty
    if resting.leaves_qty <= 0:
        resting.is_closed = True
    position = cache.positions_open(instrument_id=resting.instrument_id)[0]
    position.quantity -= Decimal(quantity)
    return OrderFilled(
        client_order_id,
        event_id,
        trade_id=event_id,
        instrument_id=resting.instrument_id,
        last_qty=Decimal(quantity),
        last_px=Decimal("100"),
        position_id=position.id,
        order_side="SELL",
    )


def order(
    client_order_id: str,
    *,
    side: str = "SELL",
    quantity: str = "6",
    reduce_only: bool = False,
    quote: bool = False,
    order_type: str = "MARKET",
    instrument: str = INSTRUMENT,
    filled: str = "0",
    price: str | None = None,
    trigger_price: str | None = None,
) -> SimpleNamespace:
    """A NautilusTrader order as the gate reads it: drafted, not yet in the cache."""
    return SimpleNamespace(
        client_order_id=client_order_id,
        strategy_id=STRATEGY,
        instrument_id=instrument,
        side=f"OrderSide.{side}",
        order_type=f"OrderType.{order_type}",
        quantity=Decimal(quantity),
        filled_qty=Decimal(filled),
        leaves_qty=Decimal(quantity) - Decimal(filled),
        is_reduce_only=reduce_only,
        reduce_only=reduce_only,
        is_quote_quantity=quote,
        is_closed=False,
        is_pending_update=False,
        is_pending_cancel=False,
        price=None if price is None else Decimal(price),
        trigger_price=None if trigger_price is None else Decimal(trigger_price),
        emulation_trigger=None,
        exec_algorithm_id=None,
        notional="10",
    )


def boundary_for(store, gate, cache, *, account_model: str = "margin", venue="BINANCE"):
    from custos.engines.nautilus.runner_safety import NautilusCachedOrderSemantics

    boundary = RunnerReservationBoundary(
        store=PlatformReservationStore(
            store, deployment_instance_id=gate.authority.deployment_instance_id
        ),
        runtime_id=gate.authority.deployment_instance_id,
        policy_id=POLICY_ID,
        fallback_breaker=breaker(),
        trading_mode=gate.authority.trading_mode,
        platform_opening_gate=gate,
    )
    boundary.bind_runtime(
        semantics=NautilusCachedOrderSemantics(cache, account_model=account_model, venue=venue)
    )
    return boundary


def order_gate(boundary, refusals: list):
    from custos.engines.nautilus.runner_safety import RunnerSafetyOrderGate

    return RunnerSafetyOrderGate(
        boundary=boundary, client_order_id_len_limit=None, on_refusal=refusals.append
    )


async def release(opening_fixture) -> None:
    store, _, lease, gate, auth, event, manifest, bundle = opening_fixture
    await store.commit_acknowledged_opening_release(
        auth,
        release_id=UUID(event["payload"]["release_id"]),
        process_lease=lease,
        capability_manifest=manifest,
        observation=bundle,
        observation_owner=store._test_observation_owner,
    )
    assert gate.current_trading_gate() == "released", "precondition: the gate is released"


def reservation_count(store) -> int:
    with store._outbox._connect() as connection:
        return connection.execute("SELECT count(*) FROM order_reservation").fetchone()[0]
