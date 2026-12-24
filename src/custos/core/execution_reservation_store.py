"""Translate a platform instance into the neutral execution reservation port."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from custos.core.engine_protocol import EngineLifecycleAuthority
from custos.core.platform_process_fence import PlatformProcessLease
from custos.core.runner_fact import RunnerStateAuthorityError


class RunnerOpeningGateClosed(RuntimeError):
    """An instance has no committed opening-release permission."""

    def __init__(self, reason_code: str) -> None:
        self.reason_code = reason_code
        super().__init__(reason_code)


SUPERSEDED_RELEASED = "superseded_released"
SUPERSEDED_UNRELEASED = "superseded_unreleased"
SUPERSEDED_VERDICTS = frozenset({SUPERSEDED_RELEASED, SUPERSEDED_UNRELEASED})


class OrderGateVerdicts(threading.local):
    """The order gate's verdicts for the actions this thread is inside, innermost last.

    Per thread because a reentrant action reuses this thread's control connection: a
    native cancel that publishes a callback synchronously runs the callback's orders
    inside the same transaction. Another thread sees its own empty stack and waits for
    the writer lock to judge for itself. Each frame carries a token, so a scope that
    tries to pop someone else's frame is an error, not a silent restore."""

    def __init__(self) -> None:
        self.frames: list[tuple[object, str]] = []

    def push(self, verdict: str) -> object:
        token = object()
        self.frames.append((token, verdict))
        return token

    def pop(self, token: object) -> None:
        if not self.frames or self.frames[-1][0] is not token:
            raise RunnerStateAuthorityError("order gate verdict scope is out of order")
        self.frames.pop()

    @property
    def current(self) -> str | None:
        return self.frames[-1][1] if self.frames else None


class PlatformOpeningGate:
    """Enforce the signed lane's durable opening boundary, without an open API."""

    def __init__(self, store: Any, authority: EngineLifecycleAuthority) -> None:
        self._store = store
        self.authority = authority
        self._process_lease: PlatformProcessLease | None = None
        self._capture_native_send: Callable[..., Any] | None = None

    def bind_process_lease(self, lease: PlatformProcessLease) -> None:
        if self._process_lease is not None or lease.authority != self.authority:
            raise RunnerStateAuthorityError("opening gate differs from the platform process lease")
        self._process_lease = lease

    def assert_released(self) -> None:
        try:
            with self.control_action():
                state = self._store._opening_gate_state(
                    self._store._outbox._opening_control.connection,
                    self.authority,
                    self._process_lease,
                )
                if state == "released":
                    if self._process_lease is None:
                        raise RunnerStateAuthorityError(
                            "released execution requires a held process"
                        )
                    from custos.core.opening_release_state import require_permission

                    require_permission(
                        self._store._identity,
                        self._store._outbox._opening_control.connection,
                        self.authority,
                        self._process_lease,
                    )
                    return
        except Exception as error:
            raise RunnerOpeningGateClosed("opening_gate_unavailable") from error
        reason = (
            "awaiting_opening_release" if state == "awaiting_release" else "opening_gate_revoked"
        )
        raise RunnerOpeningGateClosed(reason)

    @contextmanager
    def control_action(self):
        with self._store.opening_control_action(self.authority) as connection:
            if self._process_lease is None:
                yield
            else:
                with self._process_lease.dispatch_control(connection):
                    yield

    @contextmanager
    def order_dispatch_control(self, verdicts: OrderGateVerdicts):
        """Hold one order-gate action and say what the gate may let out during it.

        Used by the reservation boundary alone. Every other reader keeps the strict
        :meth:`control_action` and :meth:`assert_released`. The verdict is pushed for the
        innermost scope only and popped before the lease's closing check, the commit
        and the commit callbacks: an action started from any of those is judged again.
        """
        with self._store.opening_control_action(self.authority, order_gate=True) as connection:
            verdict = self._store._order_gate_verdict(
                connection, self.authority, self._process_lease
            )
            if self._process_lease is None:
                hold = nullcontext()
            elif verdict in SUPERSEDED_VERDICTS:
                hold = self._process_lease.retiring_dispatch_control(connection)
            else:
                hold = self._process_lease.dispatch_control(connection)
            with hold:
                token = verdicts.push(verdict)
                try:
                    yield verdict
                finally:
                    verdicts.pop(token)

    def defer_refusal(self, callback: Callable[[], None]) -> bool:
        return self._store.defer_opening_control_callback(callback)

    def defer_dispatch_until_commit(
        self, callback: Callable[[], None], *, client_order_id: str
    ) -> None:
        self._store.record_papertrade_opening_queued_sync(self._process_lease, client_order_id)
        self._store.defer_opening_dispatch_until_commit(self.authority, callback)

    def bind_native_send_capture(self, capture: Callable[..., Any]) -> None:
        if self._capture_native_send is not None or self._process_lease is None:
            raise RunnerStateAuthorityError("Papertrade Native send requires one held process")
        self._capture_native_send = capture

    def begin_papertrade_dispatch(self, client_order_id: str, intent: Any = None) -> bool:
        if self._store._outbox._opening_control.connection is not None:
            raise RunnerStateAuthorityError("Papertrade dispatch attempt requires its own commit")
        with self.control_action():
            if self._capture_native_send is not None and intent is None:
                raise RunnerStateAuthorityError(
                    "Papertrade Native send requires its original order"
                )
            native = (
                self._capture_native_send(intent.order, intent.position_id, intent.params)
                if self._capture_native_send is not None
                else None
            )
            return self._store.record_papertrade_opening_attempt_sync(
                self._process_lease, client_order_id, native=native
            )

    def arm_native_reduction(self, intent: Any) -> None:
        if self._capture_native_send is None:
            return
        binding, observed = self._capture_native_send(
            intent.order, intent.position_id, intent.params
        )
        self._store.arm_papertrade_native_close_sync(self._process_lease, binding, observed)

    async def current_observation_desired(self):
        current = await self._store.load_durable_desired_command(
            self.authority.deployment_instance_id
        )
        if (
            current.command.lifecycle_state not in {"running", "paused"}
            or EngineLifecycleAuthority.from_verified_command(current) != self.authority
        ):
            raise RunnerStateAuthorityError("risk observation authority is no longer current")
        return current

    async def current_running_desired(self):
        current = await self.current_observation_desired()
        if current.command.lifecycle_state != "running":
            raise RunnerStateAuthorityError("opening observation authority is no longer running")
        await asyncio.to_thread(self._store.load_opening_gate_state_sync, self.authority)
        return current

    def current_trading_gate(self) -> str:
        """Report release only while the same current process may actually dispatch."""
        try:
            self.assert_released()
        except RunnerOpeningGateClosed:
            return "awaiting_release"
        return "released"


@dataclass(frozen=True)
class ExecutionReservationSnapshot:
    runtime_id: UUID
    client_order_id: str
    policy_id: UUID
    reserved_notional: Decimal
    filled_exposure: Decimal
    filled_quantity: Decimal
    state: str


@dataclass(frozen=True)
class ExecutionExposureSnapshot:
    policy_id: UUID
    open_exposure: Decimal
    reserved_notional: Decimal
    total_exposure: Decimal
    max_total_notional: Decimal
    within_policy: bool
    source_digest: str | None


class PlatformReservationPort(Protocol):
    def reserve_order_notional_sync(self, **kwargs: Any) -> Any: ...
    def load_order_reservation_sync(
        self, deployment_instance_id: UUID, client_order_id: str
    ) -> Any: ...
    def has_order_reservation_sync(
        self, deployment_instance_id: UUID, client_order_id: str
    ) -> bool: ...
    def load_bought_quantities_sync(self, deployment_instance_id: UUID) -> dict[str, Decimal]: ...
    def replace_order_reservation_sync(self, **kwargs: Any) -> Any: ...
    def release_order_reservation_sync(self, **kwargs: Any) -> Any: ...
    def record_order_fill_sync(self, **kwargs: Any) -> Any: ...
    def record_position_reduction_sync(self, **kwargs: Any) -> Any: ...
    def record_position_reduction_fifo_sync(self, **kwargs: Any) -> Any: ...
    async def load_runner_exposure(self, policy_id: UUID) -> Any: ...


class PlatformReservationStore:
    def __init__(self, store: PlatformReservationPort, *, deployment_instance_id: UUID) -> None:
        if not isinstance(deployment_instance_id, UUID) or deployment_instance_id.int == 0:
            raise RunnerStateAuthorityError(
                "platform reservation binding requires an instance UUID"
            )
        self._store = store
        self._instance_id = deployment_instance_id

    def _instance(self, runtime_id: UUID) -> UUID:
        if runtime_id != self._instance_id:
            raise RunnerStateAuthorityError(
                "reservation runtime differs from bound platform instance"
            )
        return self._instance_id

    def _snapshot(self, snapshot: Any) -> ExecutionReservationSnapshot:
        if snapshot.deployment_instance_id != self._instance_id:
            raise RunnerStateAuthorityError(
                "reservation result differs from bound platform instance"
            )
        return ExecutionReservationSnapshot(
            self._instance_id,
            snapshot.client_order_id,
            snapshot.policy_id,
            snapshot.reserved_notional,
            snapshot.filled_exposure,
            snapshot.filled_quantity,
            snapshot.state,
        )

    def reserve_order_notional_sync(
        self, *, runtime_id: UUID, **fields: Any
    ) -> ExecutionReservationSnapshot:
        return self._snapshot(
            self._store.reserve_order_notional_sync(
                deployment_instance_id=self._instance(runtime_id), **fields
            )
        )

    def load_order_reservation_sync(
        self, runtime_id: UUID, client_order_id: str
    ) -> ExecutionReservationSnapshot:
        return self._snapshot(
            self._store.load_order_reservation_sync(self._instance(runtime_id), client_order_id)
        )

    def has_order_reservation_sync(self, runtime_id: UUID, client_order_id: str) -> bool:
        return self._store.has_order_reservation_sync(self._instance(runtime_id), client_order_id)

    def load_bought_quantities_sync(self, runtime_id: UUID) -> dict[str, Decimal]:
        return self._store.load_bought_quantities_sync(self._instance(runtime_id))

    def replace_order_reservation_sync(
        self, *, runtime_id: UUID, **fields: Any
    ) -> ExecutionReservationSnapshot:
        return self._snapshot(
            self._store.replace_order_reservation_sync(
                deployment_instance_id=self._instance(runtime_id), **fields
            )
        )

    def release_order_reservation_sync(
        self, *, runtime_id: UUID, **fields: Any
    ) -> ExecutionReservationSnapshot:
        return self._snapshot(
            self._store.release_order_reservation_sync(
                deployment_instance_id=self._instance(runtime_id), **fields
            )
        )

    def record_order_fill_sync(
        self, *, runtime_id: UUID, **fields: Any
    ) -> ExecutionReservationSnapshot:
        return self._snapshot(
            self._store.record_order_fill_sync(
                deployment_instance_id=self._instance(runtime_id), **fields
            )
        )

    def record_position_reduction_sync(
        self, *, runtime_id: UUID, **fields: Any
    ) -> ExecutionReservationSnapshot:
        return self._snapshot(
            self._store.record_position_reduction_sync(
                deployment_instance_id=self._instance(runtime_id), **fields
            )
        )

    def record_position_reduction_fifo_sync(
        self, *, runtime_id: UUID, **fields: Any
    ) -> ExecutionReservationSnapshot:
        return self._snapshot(
            self._store.record_position_reduction_fifo_sync(
                deployment_instance_id=self._instance(runtime_id), **fields
            )
        )

    async def load_runner_exposure(self, policy_id: UUID) -> ExecutionExposureSnapshot:
        snapshot = await self._store.load_runner_exposure(policy_id)
        return ExecutionExposureSnapshot(
            snapshot.policy_id,
            snapshot.open_exposure,
            snapshot.reserved_notional,
            snapshot.total_exposure,
            snapshot.max_total_notional,
            snapshot.within_policy,
            snapshot.source_digest,
        )
