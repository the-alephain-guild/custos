"""Runner-local order notional reservation at the execution boundary."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal, Protocol
from uuid import UUID

from custos.core.execution_reservation_store import (
    SUPERSEDED_RELEASED,
    SUPERSEDED_UNRELEASED,
    SUPERSEDED_VERDICTS,
    OrderGateVerdicts,
    PlatformOpeningGate,
    PlatformReservationStore,
    RunnerOpeningGateClosed,
)
from custos.core.fallback_breaker import FallbackBreaker
from custos.core.local_runtime_state import RuntimeLease
from custos.core.log import get_logger
from custos.core.reduce_only import REDUCE_ONLY_REFUSAL
from custos.core.reduction_claims import DurableReductionPort
from custos.core.runner_fact import RememberedClose, RunnerPostTradeRiskBreach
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
        self, command: Any, claims: ReductionClaims | None = None
    ) -> bool: ...

    def modification_request(
        self, command: Any
    ) -> tuple[Decimal, Decimal | None, Decimal | None]: ...

    def update_report(self, event: Any) -> tuple[Decimal, Decimal | None, Decimal | None]: ...

    def event_is_reconciliation(self, event: Any) -> bool: ...

    def order_is_reduce_only(self, order: Any) -> bool: ...

    def order_is_pending_update(self, order: Any) -> bool: ...

    def order_is_closed(self, order: Any) -> bool: ...

    def order_filled_quantity(self, order: Any) -> Decimal: ...

    def instrument_order_ids(self, instrument_id: Any) -> frozenset[str]: ...

    def has_open_position(self, instrument_id: Any) -> bool: ...

    def fill_notional(self, event: Any) -> Decimal: ...

    def fill_quantity(self, event: Any) -> Decimal: ...

    def fill_leaves_quantity(self, event: Any) -> Decimal | None: ...

    def order_instrument_id(self, order: Any) -> str: ...

    def order_quantity(self, order: Any) -> Decimal: ...

    def order_is_risk_reducing(self, order: Any, claims: ReductionClaims | None = None) -> bool: ...

    def event_is_risk_reducing(self, event: Any) -> bool: ...

    def event_exposure_source_order_id(self, event: Any) -> str | None: ...

    def event_position_id(self, event: Any) -> str | None: ...

    def event_instrument_id(self, event: Any) -> str | None: ...

    def event_side(self, event: Any) -> str | None: ...


def fill_source_id(source_kind: str, source_id: object) -> str:
    """The identity a fill is booked under: the venue's trade, whatever event carried it."""
    digest = hashlib.sha256(str(source_id).encode("utf-8")).hexdigest()
    return f"fill-source-v1:{source_kind}:{digest}"


def reservation_event_id(runtime_id: UUID, action: str, source_id: object, subject: str) -> str:
    return f"runner-order-reservation:{runtime_id}:{action}:{source_id}:{subject}"


class RunnerRiskIncreaseFrozenError(RuntimeError):
    """The local fallback breaker intentionally refused new exposure."""


class ExecutionControlUnavailable(RuntimeError):
    """The current controller cannot hold a serialized execution action."""


class OrderGateRefusal(RuntimeError):
    """The order gate turned an order down for a reason it names itself.

    Deliberately not a ``RunnerStateAuthorityError``: that one is reported as the
    notional policy refusing, which is not what happened."""

    def __init__(self, reason_code: str) -> None:
        self.reason_code = reason_code
        super().__init__(reason_code)


class OpeningGateSuperseded(OrderGateRefusal):
    """A later signed command replaced this node: only cancels and reductions may leave."""


class NewExposureHeld(OrderGateRefusal):
    """What became of an earlier order is not known: nothing may add exposure until it is."""


class ReduceOnlyUntilReleased(OrderGateRefusal):
    """The deployment may close its position but not add to it until a person says so."""


class OrderModificationPending(OrderGateRefusal):
    """The order already has an amendment the venue has not answered."""


@dataclass(frozen=True)
class ReductionClaims:
    """What this boundary knows of the closes resting on one instrument.

    ``by_order`` is the quantity each order this gate let out may still fill, by
    client order id; the semantics adds what the cache holds and takes the larger of
    the two per order. ``registered_modifications`` names the orders whose pending
    amendment this boundary registered: an amendment in flight that it did not
    register leaves the room unprovable. ``unprovable`` is set once a native close on
    the instrument could not be accounted for."""

    by_order: Mapping[str, Decimal] = field(default_factory=dict)
    registered_modifications: frozenset[str] = frozenset()
    unprovable: bool = False


def _non_empty_mode(trading_mode: str) -> str:
    """A blank mode would match no renewal and raise nothing while doing it."""
    mode = str(trading_mode).strip()
    if not mode:
        raise ValueError("runner reservation boundary requires a trading mode")
    return mode


def _closed_reason(verdict: str) -> str:
    if verdict == SUPERSEDED_UNRELEASED:
        return "opening_gate_superseded"
    if verdict == "awaiting_release":
        return "awaiting_opening_release"
    return "opening_gate_revoked"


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
    token: int = 0
    instrument_id: str = ""
    request: tuple[Decimal, Decimal | None, Decimal | None] | None = None


class _PendingModification:
    """An amendment sent or about to be sent, until a report can be proven to answer it.

    NautilusTrader's amendment reports carry no request identity, so a report is taken
    as the answer to this request only when nothing else could have produced it (see
    ``_attributes``). Until then the order counts at the larger of its two outcomes,
    and ``largest`` grows with every report that could not be attributed."""

    __slots__ = (
        "modification",
        "largest",
        "in_call",
        "dispatch_evidence",
        "seen_event_ids",
    )

    def __init__(self, modification: _Modification, original_quantity: Decimal) -> None:
        self.modification = modification
        self.largest = original_quantity
        self.in_call = False
        self.dispatch_evidence = False
        self.seen_event_ids: set[str] = set()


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
        self._pending_modifications: dict[str, _PendingModification] = {}
        # Per order: the amendments this run sent and how each ended, the next local
        # token, and whether the order's history is complete -- sent through this
        # gate in this run and watched from then on. A history that is not complete
        # is never read as an empty one.
        self._modification_history: dict[
            str, list[tuple[tuple[Decimal, Decimal | None, Decimal | None], str]]
        ] = {}
        self._modification_tokens: dict[str, int] = {}
        self._complete_history: set[str] = set()
        # Instruments whose native close could not be seen in the cache; ``None`` when
        # the instrument itself could not be read. Never cleared during this run.
        self._native_close_unaccounted: set[str | None] = set()
        # Reduce-only orders deliberately bypass notional reservation so a frozen or
        # temporarily unavailable policy store can never block risk reduction. Keep
        # their local ownership separately, otherwise account-wide venue events from a
        # sibling deployment are indistinguishable from this instance's protection.
        self._risk_reducing_order_ids: set[str] = set()
        self._new_exposure_held = False
        self._reduce_only: UUID | None = None
        # client_order_id -> (instrument_id, quantity still unsettled). A plain
        # close is only "reducing" against the room left after the closes already
        # accepted, so that room has to be tracked until they settle.
        self._unsettled_reductions: dict[str, tuple[str, Decimal]] = {}
        self._verdicts = OrderGateVerdicts()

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
        """Hold one serialized execution action; yields the order gate's verdict for it.

        The verdict is ``None`` on a lane without a signed opening gate."""
        with ExitStack() as stack:
            verdict = None
            if self.platform_opening_gate is not None:
                try:
                    verdict = stack.enter_context(
                        self.platform_opening_gate.order_dispatch_control(self._verdicts)
                    )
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
            yield verdict

    @property
    def order_verdict(self) -> str | None:
        """The verdict of the innermost action this thread holds, or ``None`` outside one."""
        return self._verdicts.current

    def require_order_verdict(self) -> None:
        """Refuse anything but a cancel unless the gate lets orders out at all.

        ``released`` and ``superseded_released`` go on to the per-order rules. Outside a
        held action this falls back to the strict release check, which never sees a
        retiring node as open."""
        if self.platform_opening_gate is None:
            return
        verdict = self._verdicts.current
        if verdict is None:
            self.assert_opening_released()
            return
        if verdict in {"released", SUPERSEDED_RELEASED}:
            return
        raise RunnerOpeningGateClosed(_closed_reason(verdict))

    def close_refusal(self, *, plain: bool = False) -> str | None:
        """Why the order gate would let no close out now; None where nothing here keeps it.

        Asked before protective orders are withdrawn to make room for a close: while the
        signed opening gate is shut cancels pass and orders do not, and the position would be
        left with neither. The gate asks the same of every order, and nothing is changed by
        asking: no reservation is made, and no permission granted or taken back. The answer
        is about this moment only. Anything that cannot be told is a reason.

        ``plain=False`` asks whether a reduce-only close would leave. ``plain=True`` asks
        whether the gate's state admits a plain reducing order at all: after a later signed
        command it does on a spot account only, judged by the same effective account model
        the outbound check uses. Whether there is room for it is decided when it arrives."""
        if self.platform_opening_gate is None:
            return None
        try:
            with self.dispatch_control() as verdict:
                if verdict == "released":
                    self.assert_opening_released()
                    return None
                if verdict == SUPERSEDED_RELEASED:
                    if plain and self.effective_account_model() != "spot":
                        return "superseded_plain_order"
                    return None
                raise RunnerOpeningGateClosed(_closed_reason(verdict))
        except RunnerOpeningGateClosed as error:
            return error.reason_code
        except ExecutionControlUnavailable:
            return "execution_control_unavailable"
        except Exception:  # noqa: BLE001 - an unknown failure is never permission
            return "opening_gate_unavailable"

    def effective_account_model(self) -> str:
        """``spot`` only when the connector says spot and the cache agrees; else ``margin``."""
        reader = getattr(self._semantics, "effective_account_model", None)
        if reader is None:
            return "margin"
        try:
            return "spot" if reader() == "spot" else "margin"
        except Exception as error:  # noqa: BLE001 - an unreadable model is never spot
            _log.warning("runner_account_model_unreadable", error_type=type(error).__name__)
            return "margin"

    def _claims_for(self, instrument_id: str, *, exclude: str | None = None) -> ReductionClaims:
        """The closes this gate let out on ``instrument_id``, for the capacity rule.

        An order with an amendment the venue has not answered may still fill at the
        larger of its two sizes, whichever book the amendment moved it to: an amendment
        that turned a close into added risk reserves notional, and that reservation says
        nothing about how much the order may still sell. So every pending amendment
        claims its larger outcome here, until it is answered or the order ends."""
        by_order = {
            client_order_id: quantity
            for client_order_id, (claimed, quantity) in self._unsettled_reductions.items()
            if claimed == instrument_id and client_order_id != exclude
        }
        for client_order_id, pending in self._pending_modifications.items():
            modification = pending.modification
            if (
                client_order_id == exclude
                or modification.instrument_id != instrument_id
                or modification.request is None
            ):
                continue
            larger = max(pending.largest, modification.request[0]) - self._filled_now(
                client_order_id
            )
            if larger > by_order.get(client_order_id, Decimal(0)):
                by_order[client_order_id] = larger
        return ReductionClaims(
            by_order=by_order,
            registered_modifications=frozenset(self._pending_modifications),
            unprovable=(
                instrument_id in self._native_close_unaccounted
                or None in self._native_close_unaccounted
            ),
        )

    def reduction_claims(self, instrument_id: str) -> ReductionClaims:
        """Read-only view of the claims, for a host that judges orders already resting."""
        return self._claims_for(str(instrument_id))

    def native_close_snapshot(self, instrument_id: Any) -> frozenset[str] | None:
        """The order ids the cache holds for an instrument, before a native close."""
        try:
            return frozenset(self._require_semantics().instrument_order_ids(instrument_id))
        except Exception as error:  # noqa: BLE001 - unreadable is marked after the close
            _log.warning("runner_native_close_snapshot_unreadable", error_type=type(error).__name__)
            return None

    def native_close_returned(self, instrument_id: Any, before: frozenset[str] | None) -> None:
        """Mark the instrument unaccounted when the close left nothing the cache can show.

        The order a native close builds is in the cache when the call returns, so the
        candidate set already counts it; the difference taken here only says whether
        that could be seen. When it could not, the room on this instrument is unprovable
        for the rest of the run."""
        if before is None:
            self.native_close_unaccounted(instrument_id, "native_close_snapshot_unreadable")
            return
        try:
            semantics = self._require_semantics()
            after = frozenset(semantics.instrument_order_ids(instrument_id))
            still_open = semantics.has_open_position(instrument_id)
        except Exception:  # noqa: BLE001 - unreadable after the close is unaccounted
            self.native_close_unaccounted(instrument_id, "native_close_result_unreadable")
            return
        if not (after - before) and still_open:
            self.native_close_unaccounted(instrument_id, "native_close_left_no_order")

    def native_close_unaccounted(self, instrument_id: Any, reason: str) -> None:
        key = None if instrument_id is None else str(instrument_id)
        if key in self._native_close_unaccounted:
            return
        self._native_close_unaccounted.add(key)
        _log.warning(
            "runner_native_close_unaccounted",
            instrument_id=key,
            reason_code=reason,
        )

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
        if self._verdicts.current in SUPERSEDED_VERDICTS:
            # Legs are booked one at a time, so a list refused halfway would leave the
            # earlier legs' claims behind. After a later command none is booked at all.
            raise OpeningGateSuperseded("superseded_risk_increasing")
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

        # Two outcomes of two amendments in flight are not modelled, so one at a time.
        if client_order_id in self._pending_modifications or semantics.order_is_pending_update(
            order
        ):
            raise OrderModificationPending("order_modification_pending")
        if self._verdicts.current in SUPERSEDED_VERDICTS and not semantics.order_is_reduce_only(
            order
        ):
            raise OpeningGateSuperseded("superseded_plain_order")

        instrument_id = semantics.order_instrument_id(order)
        prior_claim = self._unsettled_reductions.get(client_order_id)
        had_reservation = self._has_reservation(client_order_id)
        original = semantics.order_quantity(order)
        filled = semantics.order_filled_quantity(order)
        request = semantics.modification_request(command)
        token = self._modification_tokens.get(client_order_id, 0) + 1
        self._modification_tokens[client_order_id] = token
        common = {
            "client_order_id": client_order_id,
            "prior_reserved_notional": (
                self._reserved_notional(client_order_id) if had_reservation else None
            ),
            "prior_reduction_claim": prior_claim,
            "token": token,
            "instrument_id": instrument_id,
            "request": request,
        }
        # This order's own claim is left out of both sides: the amendment must not
        # compete with the order it amends.
        if semantics.modified_order_is_risk_reducing(
            command, self._claims_for(instrument_id, exclude=client_order_id)
        ):
            modification = _Modification(**common, reduces_exposure=True)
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
            # Until the venue answers, the order may still fill at either size.
            self._unsettled_reductions[client_order_id] = (
                instrument_id,
                max(original, request[0]) - filled,
            )
            self._pending_modifications[client_order_id] = _PendingModification(
                modification, original
            )
            return modification

        self._require_risk_increasing_allowed()
        modification = _Modification(**common, reduces_exposure=False)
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
        self._pending_modifications[client_order_id] = _PendingModification(modification, original)
        return modification

    def begin_modification_call(self, modification: _Modification) -> None:
        """The gate is about to hand this amendment to NautilusTrader."""
        pending = self._pending_modifications.get(modification.client_order_id)
        if pending is not None and pending.modification.token == modification.token:
            pending.in_call = True

    def end_modification_call(self, modification: _Modification) -> None:
        """Decide, from what was seen, whether the amendment ever left.

        Only a registration still holding this call's token is touched: one that a
        report during the call already ended, or that a reentrant amendment replaced,
        is left as it is. Seen to be pending, or answered by a report that could not be
        attributed, or with a cache that cannot be read, it stays pending. Only with no
        event for the order during the call and a readable cache that does not show it
        pending was it never sent -- refused by the strategy, identical to what rests,
        or on an order already filled -- and then both books go back."""
        pending = self._pending_modifications.get(modification.client_order_id)
        if pending is None or pending.modification.token != modification.token:
            return
        pending.in_call = False
        if pending.dispatch_evidence:
            return
        try:
            order = self.cached_order(modification.client_order_id)
            if order is None:
                return
            if self._require_semantics().order_is_pending_update(order):
                return
        except Exception:  # noqa: BLE001 - an unreadable cache keeps the larger outcome
            return
        self._end_modification(
            pending,
            outcome=None,
            event_id=f"modify-not-sent:{modification.token}",
        )

    def _end_modification(
        self, pending: _PendingModification, *, outcome: str | None, event_id: Any
    ) -> None:
        """Settle an amendment as answered (``updated``), refused, or never sent (None)."""
        modification = pending.modification
        client_order_id = modification.client_order_id
        self._pending_modifications.pop(client_order_id, None)
        if outcome is not None:
            self._modification_history.setdefault(client_order_id, []).append(
                (modification.request, outcome)
            )
        if outcome == "updated":
            if modification.reduces_exposure:
                self._unsettled_reductions[client_order_id] = (
                    modification.instrument_id,
                    modification.request[0] - self._filled_now(client_order_id),
                )
            return
        self._restore_books(modification, pending.largest, event_id=event_id)

    def _filled_now(self, client_order_id: str) -> Decimal:
        """What the order has filled, by the cache; zero when that cannot be read."""
        try:
            order = self.cached_order(client_order_id)
            if order is None:
                return Decimal(0)
            return self._require_semantics().order_filled_quantity(order)
        except Exception:  # noqa: BLE001 - counting no fill keeps the larger claim
            return Decimal(0)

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

    def _restore_books(
        self, modification: _Modification, original_quantity: Decimal, *, event_id: Any
    ) -> None:
        """Put both books back where the amendment found them.

        The order rests at its earlier size, so a close claims what of that size is still
        unfilled -- not the claim it had before: whatever filled since must not be added
        back. The notional it reserved goes back to what it was."""
        self.assert_control_current()
        client_order_id = modification.client_order_id

        if modification.prior_reduction_claim is not None:
            self._risk_reducing_order_ids.add(client_order_id)
            remaining = original_quantity - self._filled_now(client_order_id)
            if remaining > 0:
                self._unsettled_reductions[client_order_id] = (
                    modification.prior_reduction_claim[0],
                    remaining,
                )
            else:
                self._unsettled_reductions.pop(client_order_id, None)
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
                stable_event_id = fill_source_id(
                    "venue" if trade_id else "engine", trade_id or stable_event_id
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
            try:
                self._account_fill(event, event_name, client_order_id, stable_event_id)
            finally:
                self._forget_modifications_if_closed(client_order_id)
            return

        if event_name in {"OrderRejected", "OrderDenied", "OrderCanceled", "OrderExpired"}:
            # A terminal order: the only end of an amendment that could not be attributed.
            self._forget_modifications(client_order_id)

        if event_name == "OrderPendingUpdate":
            pending = self._pending_modifications.get(client_order_id)
            if pending is not None:
                pending.dispatch_evidence = True
            return

        if event_name in {"OrderUpdated", "OrderModifyRejected"}:
            self._on_modification_report(event, event_name, client_order_id, stable_event_id)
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

    def _forget_modifications(self, client_order_id: str) -> None:
        self._pending_modifications.pop(client_order_id, None)
        self._modification_history.pop(client_order_id, None)

    def _forget_modifications_if_closed(self, client_order_id: str) -> None:
        try:
            order = self.cached_order(client_order_id)
            closed = order is not None and self._require_semantics().order_is_closed(order)
        except Exception:  # noqa: BLE001 - an unreadable order keeps its registration
            return
        if closed:
            self._forget_modifications(client_order_id)

    def _on_modification_report(
        self, event: Any, event_name: str, client_order_id: str, stable_event_id: Any
    ) -> None:
        pending = self._pending_modifications.get(client_order_id)
        if pending is None:
            # Nothing registered: the order ended, or no amendment of this run is open.
            return
        event_key = str(stable_event_id)
        if event_key in pending.seen_event_ids:
            return
        pending.seen_event_ids.add(event_key)
        semantics = self._require_semantics()
        if self._attributes(pending, event, event_name):
            self._end_modification(
                pending,
                outcome="updated" if event_name == "OrderUpdated" else "rejected",
                event_id=stable_event_id,
            )
            return
        pending.dispatch_evidence = True
        if event_name != "OrderUpdated":
            return
        try:
            reported = semantics.update_report(event)[0]
        except Exception:  # noqa: BLE001 - an unreadable report changes nothing claimed
            return
        modification = pending.modification
        pending.largest = max(pending.largest, reported)
        if modification.reduces_exposure and modification.client_order_id in (
            self._unsettled_reductions
        ):
            self._unsettled_reductions[client_order_id] = (
                modification.instrument_id,
                max(pending.largest, modification.request[0]) - self._filled_now(client_order_id),
            )

    def _attributes(self, pending: _PendingModification, event: Any, event_name: str) -> bool:
        """Whether a report can only be the answer to this pending amendment.

        NautilusTrader's reports carry no request identity. A report is this request's
        answer only on an order whose whole amendment history this run watched, outside
        reconciliation; an update must report exactly the requested quantity, and the
        requested price and trigger wherever it carries them, and no earlier request may
        have asked for the same; a refusal is only attributable when every earlier
        request ended in an attributed update. Anything else keeps the larger outcome."""
        modification = pending.modification
        client_order_id = modification.client_order_id
        semantics = self._require_semantics()
        try:
            if client_order_id not in self._complete_history:
                return False
            if semantics.event_is_reconciliation(event):
                return False
            history = self._modification_history.get(client_order_id, [])
            if event_name == "OrderModifyRejected":
                return all(outcome == "updated" for _request, outcome in history)
            quantity, price, trigger = semantics.update_report(event)
        except Exception:  # noqa: BLE001 - what cannot be read cannot be attributed
            return False
        requested = modification.request
        if quantity != requested[0]:
            return False
        if price is not None and price != requested[1]:
            return False
        if trigger is not None and trigger != requested[2]:
            return False
        return not any(
            earlier[0] == quantity
            and (price is None or earlier[1] == price)
            and (trigger is None or earlier[2] == trigger)
            for earlier, _outcome in history
        )

    def _account_fill(
        self, event: Any, event_name: str, client_order_id: str, stable_event_id: Any
    ) -> None:
        semantics = self._require_semantics()
        risk_reducing = (
            client_order_id in self._risk_reducing_order_ids
            or semantics.event_is_risk_reducing(event)
        )
        source_order_id = semantics.event_exposure_source_order_id(event) if risk_reducing else None
        position_id = semantics.event_position_id(event)
        recovery = {}
        if risk_reducing:
            if client_order_id not in self._risk_reducing_order_ids and (
                source_order_id is None or not self._has_reservation(source_order_id)
            ):
                # Native closes bypass submit_order. After reconstruction the engine
                # may assign a synthetic opening id. Only a recorded exit for this
                # instance can substitute for the missing opening reservation.
                if position_id is None or not isinstance(self._store, PlatformReservationStore):
                    return
                recovery["remembered_close"] = RememberedClose(
                    client_order_id,
                    semantics.event_instrument_id(event),
                    semantics.event_side(event),
                )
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
                        **recovery,
                    )
                else:
                    if source_order_id is None or not self._has_reservation(source_order_id):
                        raise RuntimeError(
                            "risk-reducing fill has no durable opening-order exposure"
                        )
                    self._store.record_position_reduction_sync(
                        event_id=self._event_id("fill_reduce", stable_event_id, source_order_id),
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
        except RunnerPostTradeRiskBreach as exc:
            # The fill is on the books and the store refuses new exposure until the books
            # are back within the cap. Not the breaker: only an operator lifts that one, and
            # nothing here is unaccounted for.
            _log.error(
                "runner_order_fill_over_cap",
                runtime_id=str(self._runtime_id),
                client_order_id=client_order_id,
                reason=str(exc),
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
        retiring = self._verdicts.current == SUPERSEDED_RELEASED
        try:
            for order in orders:
                instrument_id = semantics.order_instrument_id(order)
                client_order_id = str(order.client_order_id)
                if allow_reductions and semantics.order_is_risk_reducing(
                    order, self._claims_for(instrument_id, exclude=client_order_id)
                ):
                    if (
                        retiring
                        and not semantics.order_is_reduce_only(order)
                        and self.effective_account_model() != "spot"
                    ):
                        # A plain close accepted now can be overtaken by a later
                        # reduce-only close and open the other side. On a margin
                        # account only reduce-only orders leave after a later command.
                        raise OpeningGateSuperseded("superseded_plain_order")
                    self._risk_reducing_order_ids.add(client_order_id)
                    self._unsettled_reductions[client_order_id] = (
                        instrument_id,
                        semantics.order_quantity(order),
                    )
                    self._complete_history.add(client_order_id)
                    continue
                self._require_risk_increasing_allowed()
                self._store.reserve_order_notional_sync(
                    event_id=self._event_id("submit", command_id, client_order_id),
                    runtime_id=self._runtime_id,
                    client_order_id=client_order_id,
                    policy_id=self._policy_id,
                    requested_notional=semantics.order_notional(order),
                )
                reservations.append(_Reservation(client_order_id=client_order_id))
                self._complete_history.add(client_order_id)
        except Exception:
            self.rollback_submit(tuple(reservations), command_id=command_id)
            raise
        return tuple(reservations)

    def _require_risk_increasing_allowed(self) -> None:
        """New exposure needs a released gate and an open breaker.

        Read from the innermost held action's verdict. Outside one it falls back to the
        strict release check -- every production caller is inside one, so that branch
        only keeps a direct call from opening anything."""
        verdict = self._verdicts.current
        if verdict is None:
            self.assert_opening_released()
        elif verdict in SUPERSEDED_VERDICTS:
            raise OpeningGateSuperseded("superseded_risk_increasing")
        elif verdict != "released":
            raise RunnerOpeningGateClosed(_closed_reason(verdict))
        if not self._fallback_breaker.allows_new_orders():
            raise RunnerRiskIncreaseFrozenError("runner fallback breaker is frozen")
        if self._new_exposure_held:
            raise NewExposureHeld("custos_runner_new_exposure_held")
        if self._reduce_only is not None:
            raise ReduceOnlyUntilReleased(REDUCE_ONLY_REFUSAL)

    def new_exposure_refusals(self) -> tuple[str, ...]:
        """Every reason this gate would refuse any order that adds exposure now, not the first.

        About this moment only. What depends on the order, or on the policy, is judged when
        there is one; nothing is reserved and nothing is changed by asking.
        """
        refusals = []
        if self.platform_opening_gate is not None:
            try:
                with self.dispatch_control() as verdict:
                    if verdict == "released":
                        self.assert_opening_released()
                    else:
                        refusals.append("opening_not_released")
            except Exception:  # noqa: BLE001 - what cannot be told is a reason too
                refusals.append("opening_not_released")
        if not self._fallback_breaker.allows_new_orders():
            refusals.append("breaker_frozen")
        if self._new_exposure_held:
            refusals.append("new_exposure_held")
        if self._reduce_only is not None:
            refusals.append("reduce_only")
        return tuple(refusals)

    @property
    def reduce_only(self) -> UUID | None:
        """The takeover, or the request, this deployment may only reduce under; or None."""
        return self._reduce_only

    def enter_reduce_only(self, identity: UUID) -> None:
        """Refuse every order that adds exposure. The store holds the same, and is written first."""
        self._reduce_only = identity

    def leave_reduce_only(self, identity: UUID) -> None:
        """Let orders add exposure again, unless something else was entered since."""
        if self._reduce_only == identity:
            self._reduce_only = None

    @property
    def new_exposure_held(self) -> bool:
        return self._new_exposure_held

    def hold_new_exposure(self, held: bool) -> None:
        """Refuse, or stop refusing, every order that adds exposure; reductions still pass.

        Not the breaker: that one is durable and only an operator clears it. This is a
        question about one order that is still open, and it ends with the answer."""
        self._new_exposure_held = held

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
        return reservation_event_id(self._runtime_id, action, source_id, client_order_id)

    @staticmethod
    def _event_data(event: Any) -> dict[str, Any]:
        converter = getattr(type(event), "to_dict", None)
        if callable(converter):
            result = converter(event)
            if isinstance(result, dict):
                return result
        return {}
