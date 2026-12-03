"""Bind the local risk ledger to one Native cache and Papertrade execution route."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import asdict
from decimal import Decimal
from fractions import Fraction
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast
from uuid import UUID

from Crypto.Hash import keccak
from nautilus_trader.model import ClientId, ClientOrderId, InstrumentId, OrderFilled, OrderStatus

from custos.core.local_runtime_state import RuntimeLease
from custos.core.order_nonexecution import (
    NativeDispatchAcknowledgement,
    NativeDispatchBinding,
    NativeDispatchSnapshot,
    NativeNoFillSettlement,
)
from custos.core.runtime_authority import RuntimeAuthorityError, RuntimeRiskPending
from custos.engines.nautilus.account_observation import (
    NativeAccountObservation,
    NativeAccountPosition,
)
from custos.engines.nautilus.order_evidence import NativeIntentBinding, NativeOrderEvidence
from custos.engines.nautilus.runner_safety import NautilusCachedOrderSemantics
from custos.engines.nautilus.runtime_storage import PapertradeRuntimeStorageProbe
from custos.local.reservations import LocalReservationStore

if TYPE_CHECKING:
    from custos.engines.nautilus.local_risk_supervisor import PapertradeRiskSupervisor
    from custos.local.risk_cohort import LocalRiskCohort


class NativeParamsFactory(Protocol):
    def submission_params_keccak256(self, params: dict[str, Any] | None = None) -> str: ...


def papertrade_position_size_matches(
    truth: NativeAccountPosition, quantity: Decimal, instrument: Any
) -> bool:
    if instrument is None or truth.use_debt or truth.entry_price_raw <= 0:
        return False
    scale = 10**instrument.size_precision
    exact = Fraction(
        truth.margin_raw * truth.leverage * truth.price_scale_raw * scale,
        10**18 * truth.entry_price_raw,
    )
    return Fraction(quantity) == Fraction(exact.numerator // exact.denominator, scale)


def matches_native_dispatch(native: NativeOrderEvidence, local: NativeDispatchSnapshot) -> bool:
    value = native.binding
    binding = local.binding
    return (
        value is not None
        and native.journal.store_id == local.journal_id
        and native.journal.sequence > local.missing_revision
        and native.account_id == binding.native_account_id
        and native.client_id == binding.client_id
        and native.client_order_id == binding.client_order_id
        and value.instrument_id == binding.instrument_id
        and value.side == binding.side
        and value.quantity == binding.quantity
        and value.quote_quantity == binding.quote_quantity
        and value.reduce_only == binding.reduce_only
        and value.target == binding.target
        and value.submission_params_keccak256 == binding.submission_params_keccak256
    )


def native_dispatch_binding(
    observation: NativeOrderEvidence, binding: NativeIntentBinding
) -> NativeDispatchBinding:
    return NativeDispatchBinding(
        client_order_id=observation.client_order_id,
        native_account_id=observation.account_id,
        client_id=observation.client_id,
        instrument_id=binding.instrument_id,
        side=binding.side,
        quantity=binding.quantity,
        quote_quantity=binding.quote_quantity,
        reduce_only=binding.reduce_only,
        target=binding.target,
        submission_params_keccak256=binding.submission_params_keccak256,
    )


def papertrade_reconciled_fill(
    observed: NativeOrderEvidence,
    account: NativeAccountObservation,
    semantics: NautilusCachedOrderSemantics,
    *,
    leverage: int,
) -> OrderFilled | None:
    """Join the journal, Native cached fill, and the reconciled venue account."""
    binding = observed.binding
    if observed.kind != "filled" or binding is None:
        return None
    cached = semantics.cached_order(ClientOrderId(observed.client_order_id))
    if (
        cached is None
        or cached.status != OrderStatus.FILLED
        or str(cached.venue_order_id) != binding.intent_id
    ):
        return None
    fills = [event for event in cached.events() if isinstance(event, OrderFilled)]
    if len(fills) != 1:
        return None
    event = fills[0]
    if (
        str(event.account_id) != observed.account_id
        or str(event.client_order_id) != observed.client_order_id
        or str(event.venue_order_id) != binding.intent_id
        or str(event.instrument_id) != binding.instrument_id
        or str(event.order_side) != binding.side
        or event.last_qty != cached.filled_qty
        or event.ts_event > account.source_timestamp * 10**9
    ):
        return None
    position_id = str(event.position_id)
    if binding.reduce_only:
        if (
            position_id != f"PT-{binding.target}"
            or any(position.position_id == position_id for position in account.positions)
            or event.last_qty.as_decimal() != binding.quantity
            or re.fullmatch(r"PTC-[0-9a-f]{32}", str(event.trade_id)) is None
        ):
            return None
        return event
    for position in account.positions:
        if position.position_id != position_id:
            continue
        source = f"papertrade:O:{position_id.removeprefix('PT-')}:".encode()
        trade_id = "PTO-" + keccak.new(data=source, digest_bits=256).hexdigest()[:32]
        collateral_value = Fraction(position.margin_raw * position.leverage, 10**18)
        if (
            position.opening_intent_id == binding.intent_id
            and position.instrument_id == binding.instrument_id
            and position.is_long == (binding.side == "BUY")
            and position.leverage == leverage
            and str(event.trade_id) == trade_id
            and event.ts_event == position.opened_at_ms * 10**6
            and Fraction(event.last_px.as_decimal())
            == Fraction(position.entry_price_raw, position.price_scale_raw)
            and Fraction(binding.quantity) == collateral_value
            and Fraction(semantics.fill_notional(event)) == collateral_value
            and papertrade_position_size_matches(
                position,
                event.last_qty.as_decimal(),
                semantics.canonical_cache.instrument(event.instrument_id),
            )
        ):
            return event
    return None


class LocalPapertradeReductions:
    def __init__(
        self,
        *,
        store: LocalReservationStore,
        account_id: str,
        client_id: str,
        storage_probe: PapertradeRuntimeStorageProbe,
        native_factory: NativeParamsFactory,
        requires_host_ack: bool = False,
    ) -> None:
        if not isinstance(store, LocalReservationStore):
            raise RuntimeAuthorityError(
                "local reductions require the concrete registered risk store"
            )
        if not isinstance(storage_probe, PapertradeRuntimeStorageProbe) or (
            storage_probe.bindings.state != store.runtime_lease.state_store
            or storage_probe.bindings.journal != store.runtime_lease.journal_store
        ):
            raise RuntimeAuthorityError(
                "local reductions require the actual registered Native stores"
            )
        self._store = store
        with self.runtime_lease.control_action():
            storage_probe.require_route(account_id=account_id, client_id=client_id)
            self._params_digest = native_factory.submission_params_keccak256
            digest = self._params_digest(None)
            if type(digest) is not str or re.fullmatch(r"0x[0-9a-f]{64}", digest) is None:
                raise RuntimeAuthorityError(
                    "Native factory does not provide a valid parameter bridge"
                )
        self._claims = store.bind_reductions(account_id=account_id, client_id=client_id)
        self._storage = storage_probe
        self._dispatch = store.bind_native_dispatch(journal=storage_probe.bindings.journal)
        self._account_id = account_id
        self._client_id = client_id
        self._requires_host_ack = requires_host_ack
        self._semantics: NautilusCachedOrderSemantics | None = None
        self._risk_supervisor: PapertradeRiskSupervisor | None = None

    @property
    def reservation_store(self) -> LocalReservationStore:
        return self._store

    @property
    def runtime_lease(self) -> RuntimeLease:
        return self._store.runtime_lease

    @property
    def runtime_id(self) -> UUID:
        return self._store.runtime_id

    @property
    def policy_id(self) -> UUID:
        return self._store.policy_id

    def bind_runtime(self, semantics: Any) -> None:
        self.runtime_lease.assert_control_current()
        if not isinstance(semantics, NautilusCachedOrderSemantics) or (
            self._semantics is not None
            and self._semantics.canonical_cache is not semantics.canonical_cache
        ):
            raise RuntimeAuthorityError("local reductions require the same canonical Native cache")
        self._semantics = semantics

    def _bound_semantics(self) -> NautilusCachedOrderSemantics:
        if self._semantics is None:
            raise RuntimeAuthorityError("local reductions have no bound Native cache")
        return self._semantics

    def require_observation_source(
        self,
        *,
        storage_probe: PapertradeRuntimeStorageProbe,
        semantics: NautilusCachedOrderSemantics,
    ) -> tuple[str, str]:
        with self.runtime_lease.control_action():
            if storage_probe is not self._storage or semantics is not self._bound_semantics():
                raise RuntimeAuthorityError(
                    "risk observation requires the same original cache and held probe"
                )
            storage_probe.require_route(account_id=self._account_id, client_id=self._client_id)
            return self._account_id, self._client_id

    def bind_risk_supervisor(self, supervisor: PapertradeRiskSupervisor) -> None:
        from custos.engines.nautilus.local_risk_supervisor import PapertradeRiskSupervisor

        with self.runtime_lease.control_action():
            if (
                type(supervisor) is not PapertradeRiskSupervisor
                or supervisor.reservation_store is not self._store
                or (self._risk_supervisor is not None and supervisor is not self._risk_supervisor)
            ):
                raise RuntimeAuthorityError("local risk supervisor cannot be replaced")
            supervisor.require_port(self)
            self._risk_supervisor = supervisor

    def prepare_submit(self, intent: Any) -> bool:
        self.runtime_lease.assert_control_current()
        semantics = self._bound_semantics()
        if intent.client_id is not None and (
            not isinstance(intent.client_id, ClientId) or str(intent.client_id) != self._client_id
        ):
            raise RuntimeAuthorityError("local submit selects another Native execution client")
        intent.bind_client_id(ClientId(self._client_id))
        if intent.order.is_reduce_only is True:
            target = semantics.papertrade_reduction_target(
                intent, account_id=self._account_id, client_id=self._client_id
            )
            self._claims.prepare(
                closing_client_order_id=str(intent.order.client_order_id), target=target
            )
            return True
        if (
            intent.order.is_reduce_only is not False
            or intent.order.is_quote_quantity is not True
            or intent.position_id is not None
            or (intent.params is not None and "papertrade_position_id" in intent.params)
        ):
            raise RuntimeAuthorityError(
                "local opening requires quote quantity without a close target"
            )
        if not isinstance(intent.order.instrument_id, InstrumentId) or not str(
            intent.order.instrument_id
        ).endswith(".PAPERTRADE"):
            raise RuntimeAuthorityError("local opening requires a Native Papertrade instrument")
        self._store.require_opening_instrument(str(intent.order.instrument_id))
        self.runtime_lease.assert_increase_allowed()
        if self._risk_supervisor is not None:
            self._risk_supervisor.require_increase_ready()
        return False

    def record_prepared(self, intent: Any) -> None:
        identifier = str(intent.order.client_order_id)
        try:
            with self.runtime_lease.control_action():
                claim = self._claims.load(identifier)
                side = str(intent.order.side)
                if side not in {"BUY", "SELL"}:
                    raise RuntimeAuthorityError("Native dispatch order direction is invalid")
                binding = NativeDispatchBinding(
                    client_order_id=identifier,
                    native_account_id=self._account_id,
                    client_id=self._client_id,
                    instrument_id=str(intent.order.instrument_id),
                    side=cast(Literal["BUY", "SELL"], side),
                    quantity=intent.order.quantity.as_decimal(),
                    quote_quantity=intent.order.is_quote_quantity,
                    reduce_only=intent.order.is_reduce_only,
                    target=claim.target.position_id.removeprefix("PT-") if claim else None,
                    submission_params_keccak256=self._params_digest(intent.params),
                )
                previous = self._dispatch.load(identifier)
                if previous is None:
                    observed = self._storage.order_evidence(identifier)
                    if (
                        observed.account_id != self._account_id
                        or observed.client_id != self._client_id
                    ):
                        raise RuntimeAuthorityError(
                            "Native Missing observation names another execution route"
                        )
                    if observed.kind != "missing":
                        raise RuntimeAuthorityError(
                            "Native client order ID already exists in the original journal"
                        )
                    missing_revision = observed.journal.sequence
                else:
                    missing_revision = previous.missing_revision
                self._dispatch.prepare(binding=binding, missing_revision=missing_revision)
        except Exception:
            self._store.record_dispatch_unknown(
                identifier, reason="native_dispatch_binding_unverified"
            )
            raise

    def begin_dispatch(self, client_order_id: str) -> bool:
        marker = self._dispatch.load(client_order_id)
        if marker is None:
            raise RuntimeAuthorityError("dispatch requires the original prepared marker")
        with self.runtime_lease.control_action():
            supervisor = self._risk_supervisor
            if not marker.binding.reduce_only:
                self.runtime_lease.assert_increase_allowed()
                if supervisor is not None:
                    supervisor.require_increase_ready()
            armed = self._dispatch.begin_dispatch(
                client_order_id, requires_ack=self._requires_host_ack
            )
            if (
                armed
                and not marker.binding.reduce_only
                and self._requires_host_ack
                and supervisor is not None
            ):
                supervisor.admit_native_dispatch(client_order_id)
            return armed

    def acknowledge_dispatch(self, raw: str) -> bool:
        with self.runtime_lease.control_action():
            if not self._requires_host_ack:
                return False
            observed = self._storage.verify_dispatch_witness(raw)
            binding = observed.binding
            if binding is None or binding.action != (
                "closePositions" if binding.reduce_only else "openPosition"
            ):
                raise RuntimeAuthorityError("dispatch witness names another Native action")
            if not binding.reduce_only:
                self.runtime_lease.assert_increase_allowed()
            self._dispatch.acknowledge(
                NativeDispatchAcknowledgement(
                    binding=native_dispatch_binding(observed, binding),
                    journal_id=observed.journal.store_id,
                    journal_revision=observed.journal.sequence,
                    intent_id=binding.intent_id,
                    command_keccak256=binding.command_keccak256,
                    deadline=binding.deadline,
                )
            )
        return True

    def mark_not_sent(self, client_order_id: str) -> None:
        self._dispatch.withdraw_unsent(client_order_id)

    def reconcile_no_fill(self, client_order_id: str) -> bool:
        try:
            with self.runtime_lease.control_action():
                observed = self._storage.order_evidence(client_order_id)
                if observed.kind != "proven_no_fill":
                    return False
                binding, proof = observed.binding, observed.proof
                if (
                    binding is None
                    or proof is None
                    or binding.action
                    != ("closePositions" if binding.reduce_only else "openPosition")
                ):
                    raise RuntimeAuthorityError(
                        "Native no-fill observation has no consistent intent"
                    )
                digest = hashlib.sha256(
                    json.dumps(
                        {"schema_version": 1, **asdict(proof)},
                        sort_keys=True,
                        separators=(",", ":"),
                        default=str,
                        allow_nan=False,
                    ).encode()
                ).hexdigest()
                self._dispatch.settle_no_fill(
                    NativeNoFillSettlement(
                        binding=native_dispatch_binding(observed, binding),
                        journal_id=observed.journal.store_id,
                        journal_revision=observed.journal.sequence,
                        sealed_at_revision=proof.sealed_at_revision,
                        intent_id=binding.intent_id,
                        command_keccak256=binding.command_keccak256,
                        proof_digest=digest,
                        source=proof.source,
                    )
                )
                return True
        except Exception:
            self._store.record_dispatch_unknown(
                client_order_id, reason="native_nonexecution_evidence_unverified"
            )
            raise

    def _recovered_fill(
        self, observed: NativeOrderEvidence, account: NativeAccountObservation
    ) -> OrderFilled | None:
        return papertrade_reconciled_fill(
            observed,
            account,
            self._bound_semantics(),
            leverage=self._store.authorization.manifest.limits.leverage,
        )

    @staticmethod
    def _same_covered_account(
        account: NativeAccountObservation, current: NativeAccountObservation
    ) -> bool:
        return (
            current.account_source_healthy
            and current.reconciliation_complete
            and current.trading_covered_block >= current.source_block
            and current.account_snapshot_keccak256 == account.account_snapshot_keccak256
        )

    def reconcile_recovery(
        self,
        account: NativeAccountObservation,
        cohort: LocalRiskCohort,
        record_order_event: Callable[[OrderFilled], None],
    ) -> bool:
        """Settle held Native evidence before deciding whether the account can stop."""
        if account.trading_covered_block < account.source_block:
            return False
        outstanding = [
            order.native_dispatch for order in cohort.orders if order.reservation.reserved_notional
        ]
        outstanding.extend(close.native_dispatch for close in cohort.closings)
        changed = False
        with self.runtime_lease.control_action():
            for marker in outstanding:
                if marker is None:
                    continue
                identifier = marker.binding.client_order_id
                observed = self._storage.order_evidence(identifier)
                if observed.kind == "proven_no_fill":
                    changed = self.reconcile_no_fill(identifier) or changed
                elif (
                    observed.kind == "missing"
                    and marker.state in {"prepared", "dispatched"}
                    and marker.process_generation < self.runtime_lease.fence.process_generation
                    and identifier not in account.pending_client_order_ids
                    and self._bound_semantics().cached_order(ClientOrderId(identifier)) is None
                ):
                    current = self._storage.account_observation()
                    if (
                        not self._same_covered_account(account, current)
                        or identifier in current.pending_client_order_ids
                    ):
                        break
                    try:
                        if marker.state == "prepared":
                            self._dispatch.recover_prepared(identifier, journal=observed.journal)
                            changed = True
                        else:
                            changed = (
                                self._dispatch.recover_unacknowledged(
                                    identifier, journal=observed.journal
                                )
                                or changed
                            )
                    except RuntimeRiskPending:
                        break
                elif (
                    observed.kind == "filled"
                    and marker.state == "dispatched"
                    and matches_native_dispatch(observed, marker)
                ):
                    event = self._recovered_fill(observed, account)
                    if event is None:
                        continue
                    current = self._storage.account_observation()
                    if not self._same_covered_account(account, current):
                        break
                    record_order_event(event)
                    changed = True
        return changed

    def dispatch_failed(self, client_order_id: str) -> None:
        if self._claims.load(client_order_id) is not None:
            self._claims.mark_unknown(client_order_id)
        else:
            self._store.record_dispatch_unknown(
                client_order_id, reason="native_outcome_unconfirmed"
            )

    def judged_risk_reducing(self, client_order_id: str) -> bool | None:
        if self._claims.load(client_order_id) is not None:
            return True
        if self._store.has_order_reservation_sync(self.runtime_id, client_order_id):
            return False
        return None

    def on_order_event(self, event: Any, *, stable_event_id: str) -> None:
        self.runtime_lease.assert_control_current()
        client_order_id = str(event.client_order_id)
        event_name = type(event).__name__
        if event_name in {"OrderRejected", "OrderDenied", "OrderCanceled", "OrderExpired"}:
            if not self.reconcile_no_fill(client_order_id):
                self.dispatch_failed(client_order_id)
            return
        if event_name != "OrderFilled":
            return
        if not isinstance(event, OrderFilled):
            self._store.record_dispatch_unknown(
                client_order_id, reason="native_fill_type_unverified"
            )
            return
        semantics = self._bound_semantics()
        reducing = self._claims.load(client_order_id) is not None
        event_id = (
            f"runner-order-reservation:{self.runtime_id}:"
            f"{'fill_reduce' if reducing else 'fill'}:{stable_event_id}:{client_order_id}"
        )
        if str(event.account_id) != self._account_id:
            self._store.retain_unapplied_fill(
                event_id=event_id,
                context=client_order_id,
                reducing=reducing,
                raw={
                    "native_account_id": str(event.account_id),
                    "position_id": str(event.position_id),
                },
            )
            return
        try:
            amount = semantics.fill_notional(event)
            quantity = semantics.fill_quantity(event)
            leaves = None if reducing else semantics.fill_leaves_quantity(event)
        except Exception:
            self._store.retain_unapplied_fill(
                event_id=event_id,
                context=client_order_id,
                reducing=reducing,
                raw=event.to_dict(),
            )
            return
        if reducing:
            self._store.record_claimed_reduction_sync(
                event_id=event_id,
                runtime_id=self.runtime_id,
                closing_client_order_id=client_order_id,
                position_id=str(event.position_id) if event.position_id is not None else "",
                instrument_id=str(event.instrument_id),
                side=str(event.order_side),
                reduction_notional=amount,
                reduction_quantity=quantity,
            )
        else:
            self._store.record_order_fill_sync(
                event_id=event_id,
                runtime_id=self.runtime_id,
                client_order_id=client_order_id,
                fill_notional=amount,
                fill_quantity=quantity,
                position_id=semantics.event_position_id(event),
                instrument_id=semantics.event_instrument_id(event),
                side=semantics.event_side(event),
                leaves_quantity=leaves,
            )
