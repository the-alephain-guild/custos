"""Runner-local order notional reservation at the execution boundary."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, Protocol
from uuid import UUID

from custos.core.execution_reservation_store import PlatformOpeningGate, RunnerOpeningGateClosed
from custos.core.fallback_breaker import FallbackBreaker
from custos.core.local_runtime_state import RuntimeLease
from custos.core.log import get_logger
from custos.core.reduction_claims import DurableReductionPort
from custos.core.runtime_authority import RuntimeAuthorityError

_log = get_logger("custos.order_reservation_boundary")


class RunnerReservationStore(Protocol):
    def reserve_order_notional_sync(self, **kwargs: Any) -> Any: ...

    def load_order_reservation_sync(
        self,
        runtime_id: UUID,
        client_order_id: str,
    ) -> Any: ...

    def has_order_reservation_sync(
        self,
        runtime_id: UUID,
        client_order_id: str,
    ) -> bool: ...

    def replace_order_reservation_sync(self, **kwargs: Any) -> Any: ...

    def release_order_reservation_sync(self, **kwargs: Any) -> Any: ...

    def record_order_fill_sync(self, **kwargs: Any) -> Any: ...

    def record_position_reduction_sync(self, **kwargs: Any) -> Any: ...

    def record_position_reduction_fifo_sync(self, **kwargs: Any) -> Any: ...

    async def load_runner_exposure(self, policy_id: UUID) -> Any: ...


class OrderSemantics(Protocol):
    def order_notional(self, order: Any) -> Decimal: ...

    def modified_order_notional(self, command: Any) -> Decimal: ...

    def modified_order_quantity(self, command: Any) -> Decimal: ...

    def modified_order_is_risk_reducing(
        self, command: Any, already_reducing: Decimal = Decimal(0)
    ) -> bool: ...

    def fill_notional(self, event: Any) -> Decimal: ...

    def fill_quantity(self, event: Any) -> Decimal: ...

    def fill_leaves_quantity(self, event: Any) -> Decimal | None: ...

    def order_instrument_id(self, order: Any) -> str: ...

    def order_quantity(self, order: Any) -> Decimal: ...

    def order_is_risk_reducing(
        self, order: Any, already_reducing: Decimal = Decimal(0)
    ) -> bool: ...

    def event_is_risk_reducing(self, event: Any) -> bool: ...

    def event_exposure_source_order_id(self, event: Any) -> str | None: ...

    def event_position_id(self, event: Any) -> str | None: ...

    def event_instrument_id(self, event: Any) -> str | None: ...

    def event_side(self, event: Any) -> str | None: ...


class RunnerRiskIncreaseFrozenError(RuntimeError):
    """The local fallback breaker intentionally refused new exposure."""


class ExecutionControlUnavailable(RuntimeError):
    """The current controller cannot hold a serialized execution action."""


def _non_empty_mode(trading_mode: str) -> str:
    """A blank mode would match no renewal and raise nothing while doing it."""
    mode = str(trading_mode).strip()
    if not mode:
        raise ValueError("runner reservation boundary requires a trading mode")
    return mode


def runner_command_id(command: Any) -> Any:
    """Read the public Nautilus command identity across supported test doubles.

    Nautilus documents the constructor argument as ``command_id`` but exposes the
    resulting identity as ``id``.  Keeping that ABI translation at this boundary
    prevents mocks with an invented ``command_id`` attribute from masking a live-only
    failure.
    """

    identity = getattr(command, "id", None)
    if identity is None:
        identity = getattr(command, "command_id", None)
    if identity is None:
        raise RuntimeError("runner execution command has no public identity")
    return identity


@dataclass(frozen=True)
class _Reservation:
    client_order_id: str
    reduction: bool = False


@dataclass(frozen=True)
class _Modification:
    """What an amendment moved, so a rejection can move it back.

    An amendment can carry an order between the two books this boundary keeps --
    the room accepted closes claim on an open position, and the notional a
    risk-increasing order reserves -- in either direction. Undoing it needs the
    state of both before the move, not just the reservation.
    """

    client_order_id: str
    prior_reserved_notional: Decimal | None
    prior_reduction_claim: tuple[str, Decimal] | None = None
    reduces_exposure: bool = True


class RunnerReservationBoundary:
    """Serialize execution intent and observations through the bound reservation store."""

    def __init__(
        self,
        *,
        store: RunnerReservationStore,
        runtime_id: UUID,
        policy_id: UUID,
        fallback_breaker: FallbackBreaker,
        trading_mode: str,
        semantics: OrderSemantics | None = None,
        control_guard: RuntimeLease | None = None,
        reduction_claims: Literal["platform_memory"] | DurableReductionPort = "platform_memory",
        platform_opening_gate: PlatformOpeningGate | None = None,
    ) -> None:
        if control_guard is not None and control_guard.fence.run_id != runtime_id:
            raise ExecutionControlUnavailable("control guard belongs to another runtime")
        self._store = store
        self._runtime_id = runtime_id
        self._policy_id = policy_id
        # A deployment runs in exactly one mode, and a safety policy is signed per
        # mode. Keeping the mode here rather than in a second registry beside the
        # boundary leaves the two nothing to disagree about.
        self._trading_mode = _non_empty_mode(trading_mode)
        self._fallback_breaker = fallback_breaker
        self._semantics = semantics
        self._control_guard = control_guard
        if platform_opening_gate is not None and (
            platform_opening_gate.authority.deployment_instance_id != runtime_id
            or platform_opening_gate.authority.trading_mode != trading_mode
        ):
            raise ExecutionControlUnavailable("opening gate belongs to another runtime")
        self.platform_opening_gate = platform_opening_gate
        self._platform_risk_observation: Callable[[UUID, bool], None] | None = None
        self._freeze_platform_risk: Callable[[], None] | None = None
        if isinstance(reduction_claims, str):
            if reduction_claims != "platform_memory" or (
                control_guard is not None and control_guard.fence.control_source == "local"
            ):
                raise RuntimeAuthorityError("local execution requires durable reduction claims")
            self._durable_reductions: DurableReductionPort | None = None
        else:
            if (
                not isinstance(control_guard, RuntimeLease)
                or control_guard.fence.control_source != "local"
                or reduction_claims.runtime_lease is not control_guard
                or reduction_claims.reservation_store is not store
                or reduction_claims.runtime_id != runtime_id
                or reduction_claims.policy_id != policy_id
            ):
                raise RuntimeAuthorityError(
                    "durable reductions differ from the actual execution binding"
                )
            self._durable_reductions = reduction_claims
            if semantics is not None:
                reduction_claims.bind_runtime(semantics)
        self._pending_modifications: dict[str, _Modification] = {}
        # Reduce-only orders deliberately bypass notional reservation so a frozen or
        # temporarily unavailable policy store can never block risk reduction. Keep
        # their local ownership separately, otherwise account-wide venue events from a
        # sibling deployment are indistinguishable from this instance's protection.
        self._risk_reducing_order_ids: set[str] = set()
        # client_order_id -> (instrument_id, quantity still unsettled). A plain
        # close is only "reducing" against the room left after the closes already
        # accepted, so that room has to be tracked until they settle.
        self._unsettled_reductions: dict[str, tuple[str, Decimal]] = {}

    def bind_runtime(self, *, semantics: OrderSemantics) -> None:
        if self._durable_reductions is not None:
            self._durable_reductions.bind_runtime(semantics)
            self._semantics = semantics
        elif self._semantics is None:
            self._semantics = semantics

    def bind_platform_risk_observation(
        self, observe: Callable[[UUID, bool], None], *, freeze: Callable[[], None]
    ) -> None:
        if self.platform_opening_gate is None or self._platform_risk_observation is not None:
            raise ExecutionControlUnavailable(
                "platform risk observation requires one signed runtime"
            )
        self._platform_risk_observation = observe
        self._freeze_platform_risk = freeze

    @property
    def uses_durable_reductions(self) -> bool:
        return self._durable_reductions is not None

    @property
    def fallback_breaker(self) -> FallbackBreaker:
        return self._fallback_breaker

    def assert_control_current(self) -> None:
        if self._control_guard is not None:
            try:
                self._control_guard.assert_control_current()
            except Exception as error:
                raise ExecutionControlUnavailable(
                    "current execution control is unavailable"
                ) from error

    def assert_opening_released(self) -> None:
        if self.platform_opening_gate is not None:
            self.platform_opening_gate.assert_released()

    def defer_opening_refusal(self, callback: Callable[[], None]) -> bool:
        if self.platform_opening_gate is None:
            return False
        return self.platform_opening_gate.defer_refusal(callback)

    @contextmanager
    def dispatch_control(self):
        with ExitStack() as stack:
            if self.platform_opening_gate is not None:
                try:
                    stack.enter_context(self.platform_opening_gate.control_action())
                except Exception as error:
                    raise ExecutionControlUnavailable(
                        "current signed opening control is unavailable"
                    ) from error
            if self._control_guard is not None:
                try:
                    stack.enter_context(self._control_guard.control_action())
                except Exception as error:
                    raise ExecutionControlUnavailable(
                        "current execution control is unavailable"
                    ) from error
            yield

    def close_refusal(self) -> str | None:
        """Why the order gate would let no close out now; None where nothing here keeps it.

        Asked before protective orders are withdrawn to make room for a close: while the
        signed opening gate is shut cancels pass and orders do not, and the position would be
        left with neither. The gate asks the same of every order, and nothing is changed by
        asking: no reservation is made, and no permission granted or taken back. The answer
        is about this moment only. Anything that cannot be told is a reason."""
        if self.platform_opening_gate is None:
            return None
        try:
            with self.dispatch_control():
                self.assert_opening_released()
        except RunnerOpeningGateClosed as error:
            return error.reason_code
        except ExecutionControlUnavailable:
            return "execution_control_unavailable"
        except Exception:  # noqa: BLE001 - an unknown failure is never permission
            return "opening_gate_unavailable"
        return None

    def bootstrap(self, forwarder: Any) -> None:
        """Register with the host's event forwarder.

        Nautilus 2.0 has no python surface on the internal message bus, so the
        wildcard subscription this used to hold is now a sink the host runs from the
        strategy's typed order callback.
        """
        if forwarder is None:
            raise RuntimeError("execution event forwarder unavailable for runner safety bridge")
        forwarder.add_order_sink("order_reservations", self.on_order_event)

    async def exposure_snapshot(self) -> Any:
        """Return the durable policy-scoped reservation/exposure aggregate."""

        return await self._store.load_runner_exposure(self._policy_id)

    def _unsettled_reduction_for(self, instrument_id: str) -> Decimal:
        """How much of this instrument's position accepted closes already claim."""
        return sum(
            (
                quantity
                for claimed_instrument, quantity in self._unsettled_reductions.values()
                if claimed_instrument == instrument_id
            ),
            Decimal(0),
        )

    def _settle_reduction(self, client_order_id: str, filled_quantity: Decimal) -> None:
        """Give back the room a fill has now actually used."""
        claim = self._unsettled_reductions.get(client_order_id)
        if claim is None:
            return
        instrument_id, outstanding = claim
        remaining = outstanding - filled_quantity
        if remaining > 0:
            self._unsettled_reductions[client_order_id] = (instrument_id, remaining)
        else:
            self._unsettled_reductions.pop(client_order_id, None)

    def before_submit_order(self, command: Any) -> tuple[_Reservation, ...]:
        if self.has_platform_risk_observation and self._has_reservation(
            str(command.order.client_order_id)
        ):
            raise RuntimeAuthorityError("Papertrade client order reservation already exists")
        if self._durable_reductions is not None:
            self.assert_control_current()
            if self._durable_reductions.prepare_submit(command):
                reservations = (_Reservation(str(command.order.client_order_id), reduction=True),)
            else:
                reservations = self._reserve_orders(
                    (command.order,), command_id=runner_command_id(command), allow_reductions=False
                )
            self._durable_reductions.record_prepared(command)
            return reservations
        reservations = self._reserve_orders((command.order,), command_id=runner_command_id(command))
        if self.has_platform_risk_observation and not reservations:
            self.platform_opening_gate.arm_native_reduction(command)
        return reservations

    def before_dispatch(self, reservations: tuple[_Reservation, ...]) -> bool:
        if self._durable_reductions is None:
            return True
        return all(
            self._durable_reductions.begin_dispatch(item.client_order_id) for item in reservations
        )

    @property
    def has_platform_risk_observation(self) -> bool:
        return self._platform_risk_observation is not None

    def defer_platform_order_dispatch(
        self, reservations: tuple[_Reservation, ...], dispatch: Callable[[], None]
    ) -> None:
        (reservation,) = reservations
        self._platform_risk_observation(self._policy_id, False)
        self.platform_opening_gate.defer_dispatch_until_commit(
            dispatch, client_order_id=reservation.client_order_id
        )

    def begin_platform_order_dispatch(
        self, reservations: tuple[_Reservation, ...], intent: Any
    ) -> bool:
        (reservation,) = reservations
        return self.platform_opening_gate.begin_papertrade_dispatch(
            reservation.client_order_id, intent
        )

    def arm_committed_platform_order(
        self, order: Any, reservations: tuple[_Reservation, ...]
    ) -> None:
        self.assert_opening_released()
        self._require_risk_increasing_allowed()
        (reservation,) = reservations
        current = self._store.load_order_reservation_sync(
            self._runtime_id, reservation.client_order_id
        )
        if (
            current.state != "reserved"
            or current.policy_id != self._policy_id
            or current.client_order_id != str(order.client_order_id)
            or current.reserved_notional != self._require_semantics().order_notional(order)
        ):
            raise RuntimeAuthorityError("Papertrade dispatch requires its committed reservation")
        self._platform_risk_observation(self._policy_id, True)

    def freeze_uncertain_platform_dispatch(self) -> None:
        self._freeze_platform_risk()
        self._fallback_breaker.fail_closed("runner_platform_dispatch_uncertain")

    def dispatch_failed(self, reservations: tuple[_Reservation, ...], *, command_id: Any) -> None:
        if self._durable_reductions is None:
            self.rollback_submit(reservations, command_id=command_id)
            return
        for item in reservations:
            self._durable_reductions.dispatch_failed(item.client_order_id)

    def orders_declined(
        self,
        orders: tuple[Any, ...],
        reservations: tuple[_Reservation, ...],
        *,
        command_id: Any,
    ) -> None:
        """The strategy's own submit turned down ``orders``, which this boundary had let out:
        none of them was sent. The reservations taken for them are released, and the room
        that closes among them claimed on a position is free again.

        A durable claim is not taken back on the strategy's word: only the venue journal shows
        what was never sent, so it is left as unknown, as after a failed dispatch."""
        if self._durable_reductions is not None:
            self.dispatch_failed(reservations, command_id=command_id)
            return
        for order in orders:
            client_order_id = str(order.client_order_id)
            self._risk_reducing_order_ids.discard(client_order_id)
            self._unsettled_reductions.pop(client_order_id, None)
        self.rollback_submit(reservations, command_id=command_id)

    def before_submit_order_list(self, command: Any) -> tuple[_Reservation, ...]:
        if self._durable_reductions is not None:
            raise RuntimeAuthorityError("local execution does not admit order lists")
        return self._reserve_orders(
            tuple(command.order_list.orders),
            command_id=runner_command_id(command),
        )

    def before_modify_order(self, command: Any) -> _Modification:
        """Judge the order the amendment would leave, and move both books to match.

        The order being modified comes from the canonical cache, not from the caller:
        2.0 identifies it by id and hands over no object, and the engine's view of
        what is resting is the one that counts. What the *amendment* asks for comes
        from the command -- reading the resting quantity for the risk judgement is
        how a legitimate close of a long 1 could be amended to sell 2, skip the
        freeze check, reserve nothing, and open a short.

        An amendment can move an order from the reducing book to the reserved one or
        back, so both are settled here. The durable book is written first: an order
        left in neither book, or in both, is worse than a refused amendment.
        """
        if self._durable_reductions is not None:
            raise RuntimeAuthorityError("local execution does not admit order modification")
        self.assert_control_current()
        semantics = self._require_semantics()
        client_order_id = str(command.client_order_id)
        order = self.cached_order(command.client_order_id)
        if order is None:
            # Said here rather than arrived at further down. Judging an order the
            # engine does not hold would be judging the caller's description of it.
            raise RuntimeError("modified order is absent from the canonical Nautilus cache")

        instrument_id = semantics.order_instrument_id(order)
        prior_claim = self._unsettled_reductions.get(client_order_id)
        had_reservation = self._has_reservation(client_order_id)
        # What other accepted closes claim on this instrument. This order's own
        # outstanding claim is excluded: counting it would have the amendment
        # compete with the order it is amending.
        claimed_elsewhere = self._unsettled_reduction_for(instrument_id)
        if prior_claim is not None and prior_claim[0] == instrument_id:
            claimed_elsewhere -= prior_claim[1]

        if semantics.modified_order_is_risk_reducing(command, claimed_elsewhere):
            modification = _Modification(
                client_order_id=client_order_id,
                prior_reserved_notional=self._reserved_notional(client_order_id)
                if had_reservation
                else None,
                prior_reduction_claim=prior_claim,
                reduces_exposure=True,
            )
            if had_reservation:
                # The reservation is what is being cancelled, not the order: this
                # order no longer adds exposure, so holding notional against it
                # would charge the policy for risk that is not there. Leaving it
                # reserved is worse than releasing it -- the fill would be accounted
                # as a reduction and the reservation would rest there until cancel,
                # while the room it claims stays invisible to the next close.
                self._store.release_order_reservation_sync(
                    event_id=self._event_id(
                        "modify_to_reducing",
                        runner_command_id(command),
                        client_order_id,
                    ),
                    runtime_id=self._runtime_id,
                    client_order_id=client_order_id,
                    reason="canceled",
                )
            self._risk_reducing_order_ids.add(client_order_id)
            self._unsettled_reductions[client_order_id] = (
                instrument_id,
                semantics.modified_order_quantity(command),
            )
            self._pending_modifications[client_order_id] = modification
            return modification

        self._require_risk_increasing_allowed()
        modification = _Modification(
            client_order_id=client_order_id,
            prior_reserved_notional=self._reserved_notional(client_order_id)
            if had_reservation
            else None,
            prior_reduction_claim=prior_claim,
            reduces_exposure=False,
        )
        new_notional = semantics.modified_order_notional(command)
        if had_reservation:
            self._store.replace_order_reservation_sync(
                event_id=self._event_id("modify", runner_command_id(command), client_order_id),
                runtime_id=self._runtime_id,
                client_order_id=client_order_id,
                new_reserved_notional=new_notional,
            )
        else:
            self._store.reserve_order_notional_sync(
                event_id=self._event_id(
                    "modify_to_increasing",
                    runner_command_id(command),
                    client_order_id,
                ),
                runtime_id=self._runtime_id,
                client_order_id=client_order_id,
                policy_id=self._policy_id,
                requested_notional=new_notional,
            )
        self._risk_reducing_order_ids.discard(client_order_id)
        self._unsettled_reductions.pop(client_order_id, None)
        self._pending_modifications[client_order_id] = modification
        return modification

    def _reserved_notional(self, client_order_id: str) -> Decimal:
        return Decimal(
            self._store.load_order_reservation_sync(
                self._runtime_id,
                client_order_id,
            ).reserved_notional
        )

    def rollback_submit(
        self,
        reservations: tuple[_Reservation, ...],
        *,
        command_id: Any,
    ) -> None:
        self.assert_control_current()
        for reservation in reservations:
            if self._durable_reductions is not None:
                self._durable_reductions.mark_not_sent(reservation.client_order_id)
                continue
            self._store.release_order_reservation_sync(
                event_id=self._event_id(
                    "submit_dispatch_failed",
                    command_id,
                    reservation.client_order_id,
                ),
                runtime_id=self._runtime_id,
                client_order_id=reservation.client_order_id,
                reason="rejected",
            )

    def rollback_modify(self, modification: _Modification, *, event_id: Any) -> None:
        """Put both books back where the amendment found them.

        The venue refused, so the resting order is the one that was there before --
        including the room it claims on the position and the notional it reserves.
        """
        self.assert_control_current()
        client_order_id = modification.client_order_id
        self._pending_modifications.pop(client_order_id, None)

        if modification.prior_reduction_claim is not None:
            self._risk_reducing_order_ids.add(client_order_id)
            self._unsettled_reductions[client_order_id] = modification.prior_reduction_claim
        else:
            self._risk_reducing_order_ids.discard(client_order_id)
            self._unsettled_reductions.pop(client_order_id, None)

        if modification.prior_reserved_notional is None:
            if not modification.reduces_exposure:
                # The amendment reserved for an order that held nothing before.
                self._store.release_order_reservation_sync(
                    event_id=self._event_id("modify_rejected", event_id, client_order_id),
                    runtime_id=self._runtime_id,
                    client_order_id=client_order_id,
                    reason="rejected",
                )
            return
        if modification.reduces_exposure:
            # The amendment released a reservation this order is holding again.
            self._store.reserve_order_notional_sync(
                event_id=self._event_id("modify_rejected", event_id, client_order_id),
                runtime_id=self._runtime_id,
                client_order_id=client_order_id,
                policy_id=self._policy_id,
                requested_notional=modification.prior_reserved_notional,
            )
            return
        self._store.replace_order_reservation_sync(
            event_id=self._event_id("modify_rejected", event_id, client_order_id),
            runtime_id=self._runtime_id,
            client_order_id=client_order_id,
            new_reserved_notional=modification.prior_reserved_notional,
        )

    def on_order_event(self, event: Any) -> None:
        self.assert_control_current()
        event_name = type(event).__name__
        data = self._event_data(event)
        client_order_id = str(
            data.get("client_order_id") or getattr(event, "client_order_id", "")
        ).strip()
        if not client_order_id:
            raise RuntimeError(f"{event_name} has no client_order_id")
        stable_event_id = (
            data.get("event_id") or data.get("trade_id") or getattr(event, "event_id", None)
        )
        if event_name == "OrderFilled":
            # Venue executions survive reconstruction of the engine event envelope.
            trade_id = data.get("trade_id") or getattr(event, "trade_id", None)
            if trade_id or stable_event_id is not None:
                source_kind = "venue" if trade_id else "engine"
                source_id = trade_id or stable_event_id
                stable_event_id = (
                    f"fill-source-v1:{source_kind}:"
                    + hashlib.sha256(str(source_id).encode("utf-8")).hexdigest()
                )
        if stable_event_id is None:
            raise RuntimeError(f"{event_name} has no stable event identity")

        if self._durable_reductions is not None:
            try:
                self._durable_reductions.on_order_event(event, stable_event_id=str(stable_event_id))
            except Exception as error:
                self._fallback_breaker.fail_closed("local_order_evidence_unavailable")
                _log.error("local_order_evidence_unavailable", error_type=type(error).__name__)
            return

        if event_name == "OrderFilled":
            semantics = self._require_semantics()
            risk_reducing = (
                client_order_id in self._risk_reducing_order_ids
                or semantics.event_is_risk_reducing(event)
            )
            source_order_id = (
                semantics.event_exposure_source_order_id(event) if risk_reducing else None
            )
            position_id = semantics.event_position_id(event)
            if risk_reducing:
                if client_order_id not in self._risk_reducing_order_ids and (
                    source_order_id is None or not self._has_reservation(source_order_id)
                ):
                    return
            elif not self._has_reservation(client_order_id):
                return
            notional = semantics.fill_notional(event)
            quantity = semantics.fill_quantity(event)
            if risk_reducing:
                self._settle_reduction(client_order_id, quantity)
            try:
                if risk_reducing:
                    if position_id is not None:
                        self._store.record_position_reduction_fifo_sync(
                            event_id=self._event_id("fill_reduce", stable_event_id, position_id),
                            runtime_id=self._runtime_id,
                            position_id=position_id,
                            reduction_notional=notional,
                            reduction_quantity=quantity,
                        )
                    else:
                        if source_order_id is None or not self._has_reservation(source_order_id):
                            raise RuntimeError(
                                "risk-reducing fill has no durable opening-order exposure"
                            )
                        self._store.record_position_reduction_sync(
                            event_id=self._event_id(
                                "fill_reduce", stable_event_id, source_order_id
                            ),
                            runtime_id=self._runtime_id,
                            client_order_id=source_order_id,
                            reduction_notional=notional,
                            reduction_quantity=quantity,
                        )
                else:
                    self._store.record_order_fill_sync(
                        event_id=self._event_id("fill", stable_event_id, client_order_id),
                        runtime_id=self._runtime_id,
                        client_order_id=client_order_id,
                        fill_notional=notional,
                        fill_quantity=quantity,
                        position_id=position_id,
                        instrument_id=semantics.event_instrument_id(event),
                        side=semantics.event_side(event),
                        leaves_quantity=semantics.fill_leaves_quantity(event),
                    )
            except Exception as exc:
                # An exchange fill is already authoritative and cannot be rejected after
                # the fact. Never let an accounting mismatch tear down the execution
                # loop (which would also prevent protective reduce-only orders). Freeze
                # new risk and let the live portfolio rebuild reconcile conservatively.
                self._fallback_breaker.fail_closed("runner_order_fill_accounting_failed")
                _log.error(
                    "runner_order_fill_accounting_failed",
                    runtime_id=str(self._runtime_id),
                    event_kind=event_name,
                    client_order_id=client_order_id,
                    error_type=type(exc).__name__,
                )
            return

        if event_name in {"OrderRejected", "OrderDenied"}:
            if client_order_id in self._risk_reducing_order_ids:
                self._risk_reducing_order_ids.discard(client_order_id)
                self._unsettled_reductions.pop(client_order_id, None)
                return
            if not self._has_reservation(client_order_id):
                return
            self._store.release_order_reservation_sync(
                event_id=self._event_id("rejected", stable_event_id, client_order_id),
                runtime_id=self._runtime_id,
                client_order_id=client_order_id,
                reason="rejected",
            )
            return

        if event_name in {"OrderCanceled", "OrderExpired"}:
            if client_order_id in self._risk_reducing_order_ids:
                self._risk_reducing_order_ids.discard(client_order_id)
                self._unsettled_reductions.pop(client_order_id, None)
                return
            if not self._has_reservation(client_order_id):
                return
            self._store.release_order_reservation_sync(
                event_id=self._event_id("canceled", stable_event_id, client_order_id),
                runtime_id=self._runtime_id,
                client_order_id=client_order_id,
                reason="canceled",
            )
            return

        if event_name == "OrderModifyRejected":
            modification = self._pending_modifications.get(client_order_id)
            if modification is not None:
                self.rollback_modify(modification, event_id=stable_event_id)
            return

        if event_name == "OrderUpdated":
            self._pending_modifications.pop(client_order_id, None)

    def _reserve_orders(
        self,
        orders: tuple[Any, ...],
        *,
        command_id: Any,
        allow_reductions: bool = True,
    ) -> tuple[_Reservation, ...]:
        self.assert_control_current()
        semantics = self._require_semantics()
        reservations: list[_Reservation] = []
        try:
            for order in orders:
                instrument_id = semantics.order_instrument_id(order)
                if allow_reductions and semantics.order_is_risk_reducing(
                    order, self._unsettled_reduction_for(instrument_id)
                ):
                    client_order_id = str(order.client_order_id)
                    self._risk_reducing_order_ids.add(client_order_id)
                    self._unsettled_reductions[client_order_id] = (
                        instrument_id,
                        semantics.order_quantity(order),
                    )
                    continue
                self._require_risk_increasing_allowed()
                client_order_id = str(order.client_order_id)
                self._store.reserve_order_notional_sync(
                    event_id=self._event_id("submit", command_id, client_order_id),
                    runtime_id=self._runtime_id,
                    client_order_id=client_order_id,
                    policy_id=self._policy_id,
                    requested_notional=semantics.order_notional(order),
                )
                reservations.append(_Reservation(client_order_id=client_order_id))
        except Exception:
            self.rollback_submit(tuple(reservations), command_id=command_id)
            raise
        return tuple(reservations)

    def _require_risk_increasing_allowed(self) -> None:
        if not self._fallback_breaker.allows_new_orders():
            raise RunnerRiskIncreaseFrozenError("runner fallback breaker is frozen")

    def _has_reservation(self, client_order_id: str) -> bool:
        return self._store.has_order_reservation_sync(
            self._runtime_id,
            client_order_id,
        )

    @property
    def policy_id(self) -> UUID:
        """The risk authorization this boundary currently reserves under."""
        return self._policy_id

    @property
    def trading_mode(self) -> str:
        """The mode this deployment runs in, and therefore whose policies apply."""
        return self._trading_mode

    def adopt_policy(self, policy_id: UUID, breaker_config: Any, *, trading_mode: str) -> None:
        """Switch to a renewed signed policy without interrupting the deployment.

        Both halves move together. Reserving requires the boundary's policy to be the
        durable head, so a boundary left on the previous revision refuses every new
        order -- while a boundary that took the new id but kept the old ceilings would
        enforce limits nobody signed.

        What is not touched is the guarding: the breaker's freeze and its high-water
        mark survive, because a renewal raises or lowers ceilings and is not a way to
        clear a trip. The risk scope is tenant + mode + runner rather than the policy
        id, so exposure and latches recorded under the previous revision stay in view.

        A policy signed for another mode is refused here rather than only being
        filtered out by whoever distributes renewals. That caller has to pick the
        right boundaries anyway; this makes picking wrongly an error instead of a
        silently lowered ceiling on a deployment nobody was renewing.
        """
        if self._durable_reductions is not None:
            raise RuntimeAuthorityError(
                "a local permit cannot be replaced by platform policy renewal"
            )
        if trading_mode != self._trading_mode:
            raise RuntimeError("runner safety policy trading mode does not match this deployment")
        self._policy_id = policy_id
        self._fallback_breaker.apply_config(breaker_config)

    def judged_risk_reducing(self, client_order_id: Any) -> bool | None:
        """What this gate decided about an order when it let the order out.

        True when it was judged to reduce exposure and so reserved nothing, False
        when it was reserved as risk-increasing, None when this gate never judged
        it. The signed facts describe an order by this answer instead of asking the
        question a second time: two judgements of one order can disagree, and the
        one that decided what the order was allowed to do is this one.
        """
        order_id = str(client_order_id)
        if self._durable_reductions is not None:
            return self._durable_reductions.judged_risk_reducing(order_id)
        if order_id in self._risk_reducing_order_ids:
            return True
        if self._has_reservation(order_id):
            return False
        return None

    def cached_order(self, client_order_id: Any) -> Any:
        """What the canonical cache holds for this id, or ``None``.

        The gate needs it to name the instrument and side of a refused modification:
        2.0 identifies an order to modify by id, so there is no object to read those
        from, and the engine's view is the one that matters anyway.
        """
        reader = getattr(self._require_semantics(), "cached_order", None)
        return None if reader is None else reader(client_order_id)

    def _require_semantics(self) -> OrderSemantics:
        if self._semantics is None:
            raise RuntimeError("runner safety boundary has no execution semantics")
        return self._semantics

    def _event_id(self, action: str, source_id: Any, client_order_id: str) -> str:
        return f"runner-order-reservation:{self._runtime_id}:{action}:{source_id}:{client_order_id}"

    @staticmethod
    def _event_data(event: Any) -> dict[str, Any]:
        converter = getattr(type(event), "to_dict", None)
        if callable(converter):
            result = converter(event)
            if isinstance(result, dict):
                return result
        return {}
