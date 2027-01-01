"""Production bridges from execution and venue facts into the signed outbox."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, cast
from uuid import UUID

from custos.core.ledger_progress import (
    WalletTrail,
    advance_wallet_trail,
    record_reported_through,
)
from custos.core.log import get_logger
from custos.core.opening_observation import (
    IndependentRiskSample,
    ObservabilityFactPlan,
    OpeningObservationBundle,
    RiskSampleUnavailable,
)
from custos.core.period_transfer import period_transfer
from custos.core.recovered_position import recovered_cycle
from custos.core.runner_command_intake import CrucibleRunnerCommandAuthenticator
from custos.core.runner_fact import (
    RunnerFactAuthority,
    RunnerFactContractError,
    RunnerFactEmitter,
    RunnerOpeningReleaseAwaitingAcknowledgement,
    RunnerStateStore,
    _signed_decimal,
    equity_snapshot,
    execution_fill,
    heartbeat,
    position_closed,
    position_snapshot,
    reconciliation_period_closed,
    runner_fact_event_id,
    settlement_fee,
    settlement_fill,
    settlement_period_closed,
    valuation_checkpoint,
    venue_ledger_snapshot_facts,
)
from custos.core.takeover_state import TakeoverBooks
from custos.core.utc_time import render_utc, render_utc_nanos
from custos.core.wallet_watch import (
    UnexplainedRow,
    WalletObservation,
    WalletReadRefused,
    WalletReports,
)

if TYPE_CHECKING:
    from custos.core.okx_ledger_binding import OkxLedgerAccountBinding, OkxLedgerObservationOwner
    from custos.engines.nautilus.okx_bill_window import OkxTradingBillWindow
    from custos.engines.nautilus.okx_cash_flow_mapping import OkxCashFlowMapping

_log = get_logger("custos.runner_fact_producer")

# How long a canceled or expired order stays attributed to this instance. The cancel
# acknowledgement and a fill can cross on the wire, and the engine accepts a fill on
# an order it already holds as canceled; letting go at the acknowledgement dropped
# that fill and the settlement facts it carries. The window is bounded so released
# attribution cannot grow without limit.
RELEASED_ORDER_RETENTION_NS = 24 * 3_600 * 1_000_000_000


def _now_ns() -> int:
    return time.time_ns()


@dataclass(frozen=True, slots=True)
class RunnerFactDeployment:
    authority: RunnerFactAuthority
    deployment_instance_id: str
    deployment_spec_id: str
    deployment_spec_digest: str
    venue: str
    connector: str
    currency: str
    reconciliation_available: bool
    strategy_version: str
    timeframe: str
    reconciliation_coverage_started_at: datetime | None = None
    valuation_checkpoint_available: bool = False
    wallet_account_missing: bool = False

    def __post_init__(self) -> None:
        if (
            str(self.authority.deployment_instance_id) != self.deployment_instance_id
            or str(self.authority.deployment_spec_id) != self.deployment_spec_id
            or self.authority.deployment_spec_digest != self.deployment_spec_digest
        ):
            raise RunnerFactContractError(
                "RunnerFactDeployment identity differs from its signed authority"
            )
        if not self.strategy_version.strip() or not self.timeframe.strip():
            raise RunnerFactContractError(
                "RunnerFactDeployment requires strategy version and timeframe metadata"
            )
        if self.reconciliation_coverage_started_at is not None and (
            self.reconciliation_coverage_started_at.tzinfo is None
            or self.reconciliation_coverage_started_at.utcoffset() is None
        ):
            raise RunnerFactContractError(
                "RunnerFactDeployment reconciliation coverage start must be timezone-aware"
            )


@dataclass(frozen=True, slots=True)
class VenueWalletLedgerWindow:
    """Raw wallet-side credits and debits over the evidence's requested interval."""

    wallet_type: str
    watermark: str
    movements: Sequence[Mapping[str, Any]]


@dataclass(frozen=True, slots=True)
class VenueLedgerEvidence:
    venue: str
    source: str
    watermark: str
    coverage_from: datetime
    observed_through: datetime
    completeness: Mapping[str, bool]
    balances: Sequence[Mapping[str, Any]]
    positions: Sequence[Mapping[str, Any]]
    fills: Sequence[Mapping[str, Any]]
    fees: Sequence[Mapping[str, Any]]
    valuation_collection_started_at: datetime | None = None
    venue_wallet_balances: Mapping[str, str] | None = None
    valuation_positions: Sequence[Mapping[str, Any]] | None = None
    cash_inventory: Sequence[Mapping[str, Any]] | None = None
    sub_account: str | None = None
    cash_flows: Sequence[Mapping[str, Any]] = ()
    valuation_wallet_type: str | None = None
    valuation_sub_account: str | None = None
    wallet_ledger: VenueWalletLedgerWindow | None = None
    # The wallet balance after this read, when the account's income explains it; kept
    # together with the period.
    wallet_trail: WalletTrail | None = None
    # The cash flows are incomplete, but nothing in the way needs a person: rows or records
    # the venue posts late may still complete them.
    cash_flows_may_settle: bool = False
    # Transfers and other rows the period could not account for, said to a person.
    unexplained_rows: tuple[UnexplainedRow, ...] = ()

    def __post_init__(self) -> None:
        if self.venue_wallet_balances is not None and self.valuation_wallet_type is None:
            raise RunnerFactContractError(
                "valuation wallet balances must name the valuation wallet they come from"
            )


@dataclass(frozen=True, slots=True)
class OwnedOkxLedgerEvidence:
    evidence: VenueLedgerEvidence
    owner: OkxLedgerObservationOwner
    account_binding: OkxLedgerAccountBinding
    raw_window: OkxTradingBillWindow
    mapping: OkxCashFlowMapping


@dataclass(frozen=True, slots=True)
class RunnerCapitalBasisSnapshot:
    """Non-secret execution-capital inputs observed by the running strategy."""

    currency: str
    venue_available: str | None
    strategy_sizing_basis: str | None
    configured_initial_capital: str
    capital_mode: str
    reserved_notional: str
    open_exposure: str
    total_exposure: str
    max_total_notional: str
    within_policy: bool


class RunnerFactObservationRetired(RunnerFactContractError):
    """No fact from this read may be signed for the retired source."""


@dataclass(frozen=True, slots=True)
class RunnerFactObservationToken:
    command_fingerprint: str | None
    runtime_identity: int
    observation_epoch: int
    source_kind: Literal["platform", "simulation"] = "platform"

    def __post_init__(self):
        if self.source_kind == "platform":
            if (
                not isinstance(self.command_fingerprint, str)
                or len(self.command_fingerprint) != 64
                or any(char not in "0123456789abcdef" for char in self.command_fingerprint)
            ):
                raise RunnerFactObservationRetired(
                    "platform observation has no exact durable command"
                )
        elif self.source_kind != "simulation" or self.command_fingerprint is not None:
            raise RunnerFactObservationRetired("observation source kind is invalid")


class RunnerFactHost(Protocol):
    async def runner_fact_opening_process_lease(self, authority, token): ...

    async def runner_fact_opening_observation_owner(self, authority, token): ...

    async def runner_fact_observation_token(
        self, authority: RunnerFactAuthority
    ) -> RunnerFactObservationToken: ...

    async def runner_fact_opening_snapshot(
        self, deployment_instance_id: str
    ) -> tuple[str, Mapping[str, Any]]: ...

    async def runner_fact_opening_bundle(
        self, deployment_instance_id: str, currency: str
    ) -> OpeningObservationBundle: ...

    def runner_fact_deployments(self) -> Sequence[RunnerFactDeployment]: ...

    async def deployment_ready(self, deployment_instance_id: str) -> bool: ...

    async def runner_fact_risk_snapshot(
        self, deployment_instance_id: str, currency: str
    ) -> tuple[Decimal, Sequence[Mapping[str, Any]]]: ...

    async def runner_fact_valuation_snapshot(
        self, deployment_instance_id: str, currency: str
    ) -> tuple[Decimal, Sequence[Mapping[str, Any]]]: ...

    async def runner_fact_cash_snapshot(
        self, deployment_instance_id: str, currency: str
    ) -> tuple[Decimal, Sequence[Mapping[str, Any]]]: ...

    async def runner_fact_capital_snapshot(
        self, deployment_instance_id: str, currency: str
    ) -> RunnerCapitalBasisSnapshot: ...

    async def runner_fact_venue_ledger(
        self, deployment_instance_id: str, coverage_from: datetime, closed_at: datetime
    ) -> VenueLedgerEvidence | OwnedOkxLedgerEvidence: ...


class WalletWatchHost(Protocol):
    """What following a wallet between period closes takes beyond ``RunnerFactHost``."""

    async def runner_fact_wallet(self, deployment_instance_id: str) -> WalletObservation | None: ...

    def sign_runner_report(self, deployment_instance_id: str, **report: Any) -> None: ...


class RunnerRuntimeLogPort(Protocol):
    def emit_sync(self, authority: RunnerFactAuthority, **event: Any) -> object: ...


def _scoped_event_id(authority: RunnerFactAuthority, kind: str, *identity: object):
    return runner_fact_event_id(authority.stream_key, kind, *identity)


def _nt_timestamp(value: Any) -> str:
    """Render a Nautilus event time exactly as the signed fact will carry it.

    Signed facts keep microsecond precision, so the sub-microsecond digits are dropped
    here; a digest computed over this string then commits to the signed value.
    """
    if isinstance(value, datetime):
        return render_utc(value)
    try:
        nanoseconds = int(value)
    except (TypeError, ValueError) as exc:
        raise RunnerFactContractError(
            "Nautilus event timestamp must be integer nanoseconds"
        ) from exc
    return render_utc_nanos(nanoseconds - nanoseconds % 1_000)


def _money(value: Any, field: str) -> tuple[str, str | None]:
    text = str(value).strip()
    if not text:
        raise RunnerFactContractError(f"{field} is empty")
    amount, separator, currency = text.partition(" ")
    return amount, currency if separator else None


def _capital_basis_fact(
    authority: RunnerFactAuthority,
    *,
    observed_at: datetime,
    venue_equity: Decimal | str | int,
    snapshot: RunnerCapitalBasisSnapshot,
    equity_sample: IndependentRiskSample | None = None,
) -> dict[str, Any]:
    """Build one signed, structured capital-basis observation.

    This is deliberately a typed message inside the existing signed RunnerFact
    stream. It never parses stdout and contains no credential or order identity.
    """

    if snapshot.currency != str(snapshot.currency).strip().upper():
        raise RunnerFactContractError("capital basis currency must be uppercase")
    decimal_fields = {
        "venue_equity": venue_equity,
        "venue_available": snapshot.venue_available,
        "strategy_sizing_basis": snapshot.strategy_sizing_basis,
        "configured_initial_capital": snapshot.configured_initial_capital,
        "reserved_notional": snapshot.reserved_notional,
        "open_exposure": snapshot.open_exposure,
        "total_exposure": snapshot.total_exposure,
        "max_total_notional": snapshot.max_total_notional,
    }
    normalized = {}
    for field, value in decimal_fields.items():
        # Send the current partial observation instead of leaving a stale,
        # complete observation on screen. Missing fields differ from real zeros.
        if value is None and field in {"venue_available", "strategy_sizing_basis"}:
            continue
        amount = Decimal(str(value))
        if not amount.is_finite():
            raise RunnerFactContractError("capital basis amounts must be finite")
        text = format(amount, "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        normalized[field] = text or "0"
    if any(Decimal(value) < 0 for value in normalized.values()):
        raise RunnerFactContractError("capital basis amounts must be non-negative")
    if snapshot.capital_mode not in {"compound", "fixed_capital"}:
        raise RunnerFactContractError("capital basis mode is not canonical")
    correlation_id = str(
        _scoped_event_id(authority, "capital_basis_correlation", observed_at.isoformat())
    )
    return {
        "kind": "RunnerRuntimeLogFact.v1",
        "event_id": str(_scoped_event_id(authority, "capital_basis", observed_at.isoformat())),
        "occurred_at": render_utc(observed_at),
        "level": "INFO",
        "component": "custos.capital_basis",
        "message": "runner_capital_basis_observed",
        "structured_fields": {
            "schema_version": 1,
            "currency": snapshot.currency,
            **normalized,
            "capital_mode": snapshot.capital_mode,
            "within_policy": snapshot.within_policy,
            **(
                {
                    "venue_equity_observed_at": equity_sample.observed_at,
                    "venue_equity_source": equity_sample.source,
                    "venue_equity_sample_id": equity_sample.sample_id,
                }
                if equity_sample is not None
                else {}
            ),
        },
        "correlation_id": correlation_id,
        "causation_id": None,
    }


def _metadata_field(value: object, field: str) -> object | None:
    if isinstance(value, Mapping):
        return value.get(field)
    return getattr(value, field, None)


def _runtime_strategy_timeframe(strategy: object | None) -> str | None:
    """Read the bar type the verified Nautilus strategy will actually use."""

    if strategy is None:
        return None
    config = _metadata_field(strategy, "config")
    platforms = _metadata_field(config, "platforms")
    nautilus = _metadata_field(platforms, "nautilus")
    bar_type = _metadata_field(nautilus, "bar_type")
    if bar_type is None:
        return None
    timeframe = str(bar_type).strip()
    if not timeframe:
        raise RunnerFactContractError("verified runtime strategy timeframe is empty")
    return timeframe


def strategy_signal_metadata(
    spec: Mapping[str, Any],
    *,
    runtime_strategy: object | None = None,
) -> tuple[str, str]:
    """Derive honest signal labels from signed input and verified runtime config."""

    source = spec.get("artifact_source")
    source = source if isinstance(source, Mapping) else {}
    snapshot = source.get("snapshot")
    snapshot = snapshot if isinstance(snapshot, Mapping) else {}
    if source.get("kind") == "strategy_release" and type(snapshot.get("release_version")) is int:
        strategy_version = f"v{snapshot['release_version']}"
    elif source.get("kind") == "development_source" and isinstance(
        snapshot.get("source_sha256"), str
    ):
        strategy_version = f"development-{snapshot['source_sha256'][:12]}"
    else:
        strategy_version = str(spec.get("strategy_version") or "unversioned").strip()

    config = spec.get("strategy_config")
    config = config if isinstance(config, Mapping) else {}
    nautilus = spec.get("nautilus_config")
    nautilus = nautilus if isinstance(nautilus, Mapping) else {}
    declared_value = config.get("timeframe") or config.get("bar_type") or nautilus.get("bar_type")
    declared_timeframe = str(declared_value).strip() if declared_value is not None else None
    if declared_timeframe == "unspecified":
        declared_timeframe = None
    runtime_timeframe = _runtime_strategy_timeframe(runtime_strategy)
    if (
        declared_timeframe is not None
        and runtime_timeframe is not None
        and declared_timeframe != runtime_timeframe
    ):
        raise RunnerFactContractError(
            "declared signal timeframe differs from verified runtime strategy timeframe"
        )
    timeframe = runtime_timeframe or declared_timeframe or "unspecified"
    if not strategy_version or not timeframe:
        raise RunnerFactContractError("strategy signal metadata is empty")
    return strategy_version, timeframe


def execution_fill_event_id(
    authority: RunnerFactAuthority, venue: str, instrument: str, trade_id: str
) -> UUID:
    """The identity of a trade's fact. It keeps the trade from being signed twice."""
    return _scoped_event_id(authority, "execution_fill", venue, instrument, trade_id)


def order_fill_facts(
    authority: RunnerFactAuthority,
    *,
    venue: str,
    currency: str,
    trade_id: str,
    client_order_id: str | None,
    venue_order_id: str,
    instrument: str,
    side: str,
    quantity: str,
    price: str,
    average_price: str,
    fee: str,
    fee_currency: str,
    order_type: str,
    liquidity: str,
    occurred_at: str,
) -> tuple[dict[str, Any], ...]:
    """The three facts of one trade, whichever way the runner learned of it."""
    fill_id = _scoped_event_id(authority, "fill_identity", venue, instrument, trade_id)
    return (
        execution_fill(
            event_id=execution_fill_event_id(authority, venue, instrument, trade_id),
            venue=venue,
            venue_trade_id=trade_id,
            client_order_id=client_order_id,
            venue_order_id=venue_order_id,
            instrument=instrument,
            side=side,
            quantity=quantity,
            price=price,
            fee=fee,
            fee_currency=fee_currency,
            currency=currency,
            occurred_at=occurred_at,
        ),
        settlement_fill(
            event_id=_scoped_event_id(authority, "settlement_fill", venue, instrument, trade_id),
            fill_id=fill_id,
            order_type=order_type,
            category=liquidity,
            price=price,
            avg_fill_price=average_price,
            currency=currency,
            filled_at=occurred_at,
        ),
        settlement_fee(
            event_id=_scoped_event_id(authority, "settlement_fee", venue, instrument, trade_id),
            fill_id=fill_id,
            amount=fee,
            currency=fee_currency,
            assessed_at=occurred_at,
        ),
    )


class RunnerFactEventBridge:
    """Synchronously commits execution events to SQLite before returning."""

    def __init__(
        self,
        *,
        emitter: RunnerFactEmitter,
        deployment: RunnerFactDeployment,
        runtime_log_emitter: RunnerRuntimeLogPort | None = None,
        quantity_to_base: Callable[[str, str], str] | None = None,
        order_reduces_exposure: Callable[[str], bool | None] | None = None,
        order_is_closed: Callable[[str], bool] | None = None,
    ) -> None:
        self._emitter = emitter
        self._deployment = deployment
        self._quantity_to_base = quantity_to_base
        # The submission gate's verdict on each order it let out. Without it the
        # reduce-only flag is the only evidence, and a spot venue refuses that flag.
        self._order_reduces_exposure = order_reduces_exposure
        self._order_is_closed = order_is_closed
        self._runtime_log_emitter = runtime_log_emitter
        self._order_directions: dict[str, str] = {}
        self._order_roles: dict[str, str] = {}
        self._owned_order_ids: set[str] = set()
        self._recovered_position: TakeoverBooks | None = None
        self._recovered_close: tuple[tuple[str, ...], dict[str, Any]] | None = None

    def bind_recovered_position(self, books: TakeoverBooks) -> None:
        """Only the first close after a non-flat Binance takeover spans two engines."""
        if books.lots:
            self._recovered_position = books

    @property
    def authority(self) -> RunnerFactAuthority:
        return self._deployment.authority

    def bootstrap(self, forwarder: Any) -> None:
        """Register with the host's event forwarder.

        Nautilus 2.0 has no python surface on the internal message bus, so the
        wildcard subscriptions this used to hold are now sinks the host runs from
        the strategy's typed callbacks.
        """
        if forwarder is None:
            raise RuntimeError("execution event forwarder unavailable for RunnerFact bridge")
        self._recall_orders()
        forwarder.add_order_sink("runner_facts", self._on_order_event)
        forwarder.add_position_sink("runner_facts", self._on_position_event)
        _log.info(
            "runner_fact_bridge_attached",
            deployment_instance_id=self._deployment.deployment_instance_id,
            deployment_spec_id=str(self._deployment.authority.deployment_spec_id),
        )

    def _on_order_event(self, event: Any) -> None:
        event_name = type(event).__name__
        if event_name == "OrderInitialized":
            self._on_order_initialized(event)
            return
        client_order_id = self._event_client_order_id(event)
        if client_order_id and client_order_id not in self._owned_order_ids:
            # A live venue stream is account-wide. Separate deployment nodes can see
            # sibling/manual orders on the same account; only a locally initialized
            # order may enter this instance-scoped signed fact stream.
            if event_name == "OrderFilled":
                self._report_unowned_fill(event, client_order_id)
            return
        if event_name == "OrderSubmitted":
            self._on_order_lifecycle(event, lifecycle="submitted", level="INFO")
            return
        if event_name in {"OrderRejected", "OrderDenied"}:
            self._on_order_lifecycle(
                event,
                lifecycle="rejected",
                level="WARN",
                include_reason=True,
            )
            return
        if event_name == "OrderCanceled":
            self._on_order_lifecycle(event, lifecycle="canceled", level="INFO")
            return
        if event_name == "OrderExpired":
            self._on_order_lifecycle(event, lifecycle="expired", level="WARN")
            return
        if event_name == "OrderFillVoided":
            self._report_fill_voided(event, client_order_id)
            return
        if event_name != "OrderFilled":
            return
        self._emit_order_fill(event)
        self._release_if_filled(client_order_id)

    def _release_if_filled(self, client_order_id: str) -> None:
        """Let go of an order whose last unit traded, as of one that was cancelled.

        A restart asks the venue about every order that is still held, and the venue does not
        keep old ones for ever.
        """
        if not client_order_id or self._order_is_closed is None:
            return
        try:
            if self._order_is_closed(client_order_id):
                self._release_order(client_order_id)
        except Exception as exc:  # noqa: BLE001 - the fill is signed; holding on is harmless
            _log.warning(
                "runner_fact_filled_order_not_released",
                client_order_id=client_order_id,
                error_type=type(exc).__name__,
            )

    def recovered_opening_facts(self, event: Any) -> tuple[dict[str, Any], ...]:
        """Build facts for a fill matched to the original reservation and Native journal."""
        if (
            self._deployment.connector != "papertrade"
            or self._deployment.authority.trading_mode != "live"
            or type(event).__name__ != "OrderFilled"
            or not self._event_client_order_id(event)
            or not getattr(event, "trade_id", None)
        ):
            raise RunnerFactContractError("recovered Papertrade opening lacks its fill identity")
        return self._order_fill_facts(event)

    def emit_recovered_opening_facts(self, facts: tuple[dict[str, Any], ...]) -> None:
        self._emitter.emit_sync(self._deployment.authority, facts)

    def _emit_order_fill(self, event: Any) -> None:
        try:
            self._emitter.emit_sync(self._deployment.authority, self._order_fill_facts(event))
        except Exception as exc:  # the forwarder isolates and records audit failures
            _log.error("runner_fact_execution_event_failed", error=str(exc))
            raise

    def _order_fill_facts(self, event: Any) -> tuple[dict[str, Any], ...]:
        data = type(event).to_dict(event)
        authority = self._deployment.authority
        venue = self._deployment.venue
        stable_trade_id = str(data.get("trade_id") or data.get("event_id") or "").strip()
        if not stable_trade_id:
            raise RunnerFactContractError("OrderFilled has no stable trade identity")
        client_order_id = str(data.get("client_order_id") or "").strip() or None
        venue_order_id = str(data.get("venue_order_id") or "").strip()
        if not venue_order_id:
            if client_order_id is None:
                raise RunnerFactContractError("OrderFilled has no venue or client order id")
            venue_order_id = f"sandbox:{client_order_id}"
        fee_amount, fee_currency = _money(data.get("commission", "0"), "commission")
        currency = self._deployment.currency
        fee_currency = (fee_currency or currency).upper()
        occurred_at = _nt_timestamp(data.get("ts_event"))
        instrument = str(data.get("instrument_id") or "")
        quantity = str(data.get("last_qty") or "")
        if self._quantity_to_base is not None:
            quantity = self._quantity_to_base(instrument, quantity)
        return order_fill_facts(
            authority,
            venue=venue,
            currency=currency,
            trade_id=stable_trade_id,
            client_order_id=client_order_id,
            venue_order_id=venue_order_id,
            instrument=instrument,
            side=str(data.get("order_side") or ""),
            quantity=quantity,
            price=str(data.get("last_px") or ""),
            average_price=str(data.get("avg_px") or data.get("last_px") or ""),
            fee=fee_amount,
            fee_currency=fee_currency,
            order_type=str(data.get("order_type") or "unknown"),
            liquidity=str(data.get("liquidity_side") or "execution"),
            occurred_at=occurred_at,
        )

    def _on_order_initialized(self, event: Any) -> None:
        try:
            data = type(event).to_dict(event)
            authority = self._deployment.authority
            event_id = str(data.get("event_id") or "").strip()
            client_order_id = str(data.get("client_order_id") or "").strip()
            stable_identity = event_id or client_order_id
            if not stable_identity:
                raise RunnerFactContractError("OrderInitialized has no stable event/order identity")
            instrument = str(data.get("instrument_id") or "").strip()
            if not instrument:
                raise RunnerFactContractError("OrderInitialized has no instrument identity")
            side = str(data.get("order_side") or "").strip().lower().split(".")[-1]
            if side not in {"buy", "sell"}:
                raise RunnerFactContractError("OrderInitialized has an unsupported order side")
            reduce_only = bool(data.get("reduce_only"))
            order_type = str(data.get("order_type") or "unknown").strip().upper()
            quantity = str(data.get("quantity") or "").strip()
            if not quantity:
                raise RunnerFactContractError("OrderInitialized has no requested quantity")
            reducing = self._reduces_exposure(
                authority, client_order_id, instrument, reduce_only, stable_identity
            )
            protective = reducing and any(
                marker in order_type for marker in ("STOP", "TAKE_PROFIT", "TRAILING")
            )
            direction: Literal["flat", "long", "short"]
            if reducing:
                direction = "flat"
            elif side == "buy":
                direction = "long"
            else:
                direction = "short"
            order_role = (
                "protective_stop"
                if protective
                else "position_reduction"
                if reducing
                else "strategy_entry"
            )
            lifecycle_side = side if reducing else direction
            if client_order_id:
                self._remember_order(client_order_id, lifecycle_side, order_role)
            occurred_at = _nt_timestamp(data.get("ts_event") or data.get("ts_init"))
            if self._runtime_log_emitter is not None:
                self._runtime_log_emitter.emit_sync(
                    authority,
                    level="INFO",
                    component="custos.execution.order",
                    message="order_initialized",
                    structured_fields={
                        "client_order_id": client_order_id,
                        "instrument": instrument,
                        "side": lifecycle_side,
                        "lifecycle": "initialized",
                        "order_role": order_role,
                        "order_type": order_type.lower(),
                        "quantity": quantity,
                    },
                    correlation_id=_scoped_event_id(
                        authority, "order_trace", client_order_id or stable_identity
                    ),
                )
            if protective:
                return
            input_document = {
                "client_order_id": client_order_id or None,
                "direction": direction,
                "event_id": event_id or None,
                "instrument": instrument,
                "occurred_at": occurred_at,
                "quantity": quantity,
                "strategy_version": self._deployment.strategy_version,
                "timeframe": self._deployment.timeframe,
            }
            input_digest = hashlib.sha256(
                json.dumps(
                    input_document,
                    ensure_ascii=True,
                    separators=(",", ":"),
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()
            self._emitter.emit_strategy_signal_sync(
                authority,
                fact_id=_scoped_event_id(authority, "strategy_signal", stable_identity),
                instrument=instrument,
                client_order_id=client_order_id or None,
                timeframe=self._deployment.timeframe,
                direction=direction,
                occurred_at=occurred_at,
                input_digest=input_digest,
                strategy_version=self._deployment.strategy_version,
                trace_id=_scoped_event_id(authority, "strategy_trace", stable_identity),
            )
        except Exception as exc:  # the forwarder isolates and records audit failures
            _log.error("runner_strategy_signal_event_failed", error=str(exc))
            raise

    def _reduces_exposure(
        self,
        authority: RunnerFactAuthority,
        client_order_id: str,
        instrument: str,
        reduce_only: bool,
        stable_identity: str,
    ) -> bool:
        """Whether this order reduces exposure, as the submission gate decided.

        Reduce-only is enough on its own. Otherwise the gate's verdict decides. When
        there is a gate but no verdict -- it never judged this order, or asking it
        failed -- this does not guess: it reads the flag as before and records, as a
        signed runtime log, that the flag was all it had.
        """
        if reduce_only or self._order_reduces_exposure is None:
            return reduce_only
        error_type = None
        try:
            verdict = self._order_reduces_exposure(client_order_id) if client_order_id else None
        except Exception as exc:  # noqa: BLE001 - recorded below; the fact still goes out
            verdict, error_type = None, type(exc).__name__
        if verdict is not None:
            return verdict
        _log.warning(
            "runner_fact_order_role_inference_unavailable",
            deployment_instance_id=self._deployment.deployment_instance_id,
            client_order_id=client_order_id,
            error_type=error_type,
        )
        if self._runtime_log_emitter is not None:
            fields: dict[str, Any] = {
                "client_order_id": client_order_id,
                "instrument": instrument,
                "fallback": "reduce_only_flag",
            }
            if error_type is not None:
                fields["error_type"] = error_type
            self._runtime_log_emitter.emit_sync(
                authority,
                level="WARN",
                component="custos.execution.order",
                message="order_role_inference_unavailable",
                structured_fields=fields,
                correlation_id=_scoped_event_id(
                    authority, "order_trace", client_order_id or stable_identity
                ),
            )
        return reduce_only

    def record_local_refusal(
        self,
        *,
        client_order_id: str,
        instrument_id: str,
        side: str,
        reason_code: str,
    ) -> None:
        """Record an order the runner refused before nautilus ever saw it.

        2.0 only adds an order to the cache and publishes its initialized event
        inside submit, so an order the safety gate stops never existed as far as
        nautilus is concerned and produces no rejection event. Without this the
        refusal would appear in no signed fact at all -- the exposure would be
        contained and the containment unrecorded.
        """
        if self._runtime_log_emitter is None:
            return
        authority = self._deployment.authority
        fields = {
            "client_order_id": client_order_id,
            "instrument": instrument_id,
            "side": side or "unknown",
            "lifecycle": "refused",
            "order_role": self._order_roles.get(client_order_id, "strategy_order"),
            "reason_code": reason_code,
        }
        self._runtime_log_emitter.emit_sync(
            authority,
            level="WARN",
            component="custos.execution.order",
            message="order_refused",
            structured_fields=fields,
            correlation_id=_scoped_event_id(authority, "order_trace", client_order_id),
        )
        self._order_directions.pop(client_order_id, None)
        self._order_roles.pop(client_order_id, None)

    def _remember_order(self, client_order_id: str, direction: str, order_role: str) -> None:
        self._owned_order_ids.add(client_order_id)
        self._order_directions[client_order_id] = direction
        self._order_roles[client_order_id] = order_role
        self._emitter.remember_order(
            deployment_instance_id=self._deployment.deployment_instance_id,
            client_order_id=client_order_id,
            direction=direction,
            order_role=order_role,
        )

    def _forget_order(self, client_order_id: str) -> None:
        self._order_directions.pop(client_order_id, None)
        self._order_roles.pop(client_order_id, None)
        self._owned_order_ids.discard(client_order_id)
        self._emitter.forget_order(
            deployment_instance_id=self._deployment.deployment_instance_id,
            client_order_id=client_order_id,
        )

    def _release_order(self, client_order_id: str) -> None:
        now_ns = _now_ns()
        self._emitter.release_order(
            deployment_instance_id=self._deployment.deployment_instance_id,
            client_order_id=client_order_id,
            released_at_ns=now_ns,
        )
        self._prune_released_orders(now_ns)

    def _prune_released_orders(self, now_ns: int) -> None:
        expired = self._emitter.prune_released_orders(
            deployment_instance_id=self._deployment.deployment_instance_id,
            released_before_ns=now_ns - RELEASED_ORDER_RETENTION_NS,
        )
        for client_order_id in expired:
            self._order_directions.pop(client_order_id, None)
            self._order_roles.pop(client_order_id, None)
            self._owned_order_ids.discard(client_order_id)

    def _report_unowned_fill(self, event: Any, client_order_id: str) -> None:
        """Say so when a fill is left unsigned; it is an execution that happened."""
        try:
            data = type(event).to_dict(event)
        except Exception:  # noqa: BLE001 - the report must not fail where the drop did not
            data = {}
        _log.warning(
            "runner_fact_fill_for_unowned_order_dropped",
            deployment_instance_id=self._deployment.deployment_instance_id,
            client_order_id=client_order_id,
            trade_id=str(data.get("trade_id") or ""),
            instrument=str(data.get("instrument_id") or ""),
            reason="not placed by this instance, or released longer ago than the window",
            retention_hours=RELEASED_ORDER_RETENTION_NS // (3_600 * 1_000_000_000),
        )

    def _report_fill_voided(self, event: Any, client_order_id: str) -> None:
        """Say so when a signed fill is voided; no fact corrects it yet.

        The settlement and reconciliation facts already sent for the fill keep the
        voided quantity until a correction fact exists, so the void has to be visible.
        """
        try:
            data = type(event).to_dict(event)
        except Exception:  # noqa: BLE001 - the report must not fail where silence did not
            data = {}
        _log.warning(
            "runner_fact_fill_voided_not_corrected",
            deployment_instance_id=self._deployment.deployment_instance_id,
            client_order_id=client_order_id,
            trade_id=str(data.get("trade_id") or ""),
            correction_id=str(data.get("correction_id") or ""),
            voided_quantity=str(data.get("voided_qty") or ""),
            is_reopened=bool(data.get("is_reopened")),
            reason="settlement and reconciliation facts are not corrected for a voided fill",
        )

    def _recall_orders(self) -> None:
        """Load this instance's orders before the first report can reach the filter.

        Scoped to the deployment instance, so a sibling instance sharing the venue
        account -- or anything placed by hand -- is still refused.
        """
        self._prune_released_orders(_now_ns())
        remembered = self._emitter.recall_orders(self._deployment.deployment_instance_id)
        for client_order_id, (direction, order_role) in remembered.items():
            self._owned_order_ids.add(client_order_id)
            self._order_directions[client_order_id] = direction
            self._order_roles[client_order_id] = order_role
        if remembered:
            _log.info(
                "runner_fact_bridge_order_attribution_restored",
                deployment_instance_id=self._deployment.deployment_instance_id,
                order_count=len(remembered),
            )

    def _on_order_lifecycle(
        self,
        event: Any,
        *,
        lifecycle: str,
        level: str,
        include_reason: bool = False,
    ) -> None:
        try:
            data = type(event).to_dict(event)
            client_order_id = str(data.get("client_order_id") or "").strip()
            if not client_order_id:
                raise RunnerFactContractError("order lifecycle event has no client order id")
            if self._runtime_log_emitter is not None:
                self._log_order_lifecycle(
                    data,
                    client_order_id,
                    lifecycle=lifecycle,
                    level=level,
                    include_reason=include_reason,
                )
            # Letting go of an order the venue has finished with is not a logging
            # concern: an instance with no runtime log sink must still stop owning it,
            # or the durable attribution grows without bound. A rejected order was
            # never accepted and the engine refuses a fill on it, so it goes at once;
            # a canceled or expired one can still be filled, so it is only released.
            if lifecycle == "rejected":
                self._forget_order(client_order_id)
            elif lifecycle in {"canceled", "expired"}:
                self._release_order(client_order_id)
        except Exception as exc:  # the forwarder isolates and records audit failures
            _log.error("runner_order_lifecycle_event_failed", error=str(exc))
            raise

    def _log_order_lifecycle(
        self,
        data: Mapping[str, Any],
        client_order_id: str,
        *,
        lifecycle: str,
        level: str,
        include_reason: bool,
    ) -> None:
        if self._runtime_log_emitter is None:
            return
        instrument = str(data.get("instrument_id") or "").strip()
        if not instrument:
            raise RunnerFactContractError("order lifecycle event has no instrument identity")
        side = self._order_directions.get(client_order_id)
        if side is None:
            raw_side = str(data.get("order_side") or "").strip().lower().split(".")[-1]
            side = {"buy": "long", "sell": "short"}.get(raw_side)
        if side is None:
            raise RunnerFactContractError("order lifecycle event has no known side")
        fields: dict[str, Any] = {
            "client_order_id": client_order_id,
            "instrument": instrument,
            "side": side,
            "lifecycle": lifecycle,
            "order_role": self._order_roles.get(client_order_id, "strategy_order"),
        }
        if include_reason:
            reason = str(data.get("reason") or "unknown_rejection").strip()
            fields["reason_code"] = reason or "unknown_rejection"
        authority = self._deployment.authority
        self._runtime_log_emitter.emit_sync(
            authority,
            level=level,
            component="custos.execution.order",
            message=f"order_{lifecycle}",
            structured_fields=fields,
            correlation_id=_scoped_event_id(authority, "order_trace", client_order_id),
        )

    @staticmethod
    def _event_client_order_id(event: Any) -> str:
        # Third-party event decoding must fail closed without killing execution.
        try:
            data = type(event).to_dict(event)
        except Exception:  # noqa: BLE001
            data = {}
        return str(data.get("client_order_id") or getattr(event, "client_order_id", "")).strip()

    def _on_position_event(self, event: Any) -> None:
        if type(event).__name__ != "PositionClosed":
            return
        try:
            data = self._position_event_data(event)
            authority = self._deployment.authority
            event_identity = str(data.get("event_id") or "").strip()
            position_identity = str(data.get("position_id") or "").strip()
            opening_order = str(data.get("opening_order_id") or "").strip()
            if not event_identity or not position_identity or not opening_order:
                raise RunnerFactContractError(
                    "PositionClosed lacks stable event/position lifecycle identity"
                )
            pnl, pnl_currency = _money(data.get("realized_pnl", "0"), "realized_pnl")
            currency = (
                pnl_currency or str(data.get("currency") or self._deployment.currency)
            ).upper()
            if currency != self._deployment.currency:
                raise RunnerFactContractError(
                    "position PnL currency differs from the deployment settlement currency"
                )
            opened_at = _nt_timestamp(data.get("ts_opened"))
            closed_at = _nt_timestamp(data.get("ts_closed") or data.get("ts_event"))
            instrument = str(data.get("instrument_id") or "")
            closing_order = str(data.get("closing_order_id") or "")
            source = (
                event_identity,
                position_identity,
                instrument,
                opening_order,
                closing_order,
                opened_at,
                closed_at,
                pnl,
                currency,
            )
            if self._recovered_close is not None and self._recovered_close[0][0] == event_identity:
                original, recorded = self._recovered_close
                if source != original:
                    raise RunnerFactContractError("replayed position close changed")
                self._emitter.emit_sync(authority, (recorded,))
                return
            if self._recovered_position is not None:
                # The engine seeds its new position at restart, with a synthetic
                # opening order and no prior fees. Use the actual signed trades.
                cycle = recovered_cycle(
                    self._emitter.current_position_fills(authority),
                    self._recovered_position,
                    position=position_identity,
                    instrument=instrument,
                    venue=self._deployment.venue,
                    currency=currency,
                    closing_order=closing_order,
                    closed_at=closed_at,
                )
                opening_order, opened_at = cycle.opening_order, cycle.opened_at
                pnl = format(cycle.net, "f")
            fact = position_closed(
                event_id=_scoped_event_id(authority, "position_closed", event_identity),
                # A netting slot keeps its engine position id across every reopen, so
                # the slot alone names all of its lifecycles alike. The order that opened
                # this lifecycle and the instant it opened tell them apart.
                position_id=_scoped_event_id(
                    authority,
                    "position_lifecycle",
                    position_identity,
                    opening_order,
                    opened_at,
                ),
                realized_pnl=pnl,
                currency=currency,
                opened_at=opened_at,
                closed_at=closed_at,
            )
            self._emitter.emit_sync(authority, (fact,))
            if self._recovered_position is not None:
                self._recovered_close = source, fact
                self._recovered_position = None
        except Exception as exc:  # the forwarder isolates and records audit failures
            _log.error("runner_fact_position_event_failed", error=str(exc))
            raise

    @staticmethod
    def _position_event_data(event: Any) -> dict[str, Any]:
        converter = getattr(type(event), "to_dict", None)
        if callable(converter):
            converted = converter(event)
            if isinstance(converted, dict):
                return converted
        return {
            field: getattr(event, field, None)
            for field in (
                "currency",
                "event_id",
                "instrument_id",
                "opening_order_id",
                "closing_order_id",
                "position_id",
                "realized_pnl",
                "ts_closed",
                "ts_event",
                "ts_opened",
            )
        }


def _opening_release_ready(host: RunnerFactHost, instance: str) -> bool:
    ready = getattr(host, "runner_fact_opening_release_ready", None)
    return callable(ready) and ready(instance) is True


async def observe_pending_opening_release(
    deployment: RunnerFactDeployment,
    observation: OpeningObservationBundle | None = None,
    *,
    host: RunnerFactHost,
    state_store: RunnerStateStore,
    authenticator: CrucibleRunnerCommandAuthenticator,
    manifest: Mapping[str, Any],
) -> None:
    """Resolve a current release, apply a Native confirmation, or restore continuity."""
    authority = deployment.authority
    instance = deployment.deployment_instance_id
    try:
        pending = await asyncio.to_thread(
            state_store.load_pending_opening_release,
            authority.deployment_instance_id,
            authenticator,
        )
        if not await host.deployment_ready(instance):
            return
        takeover = getattr(host, "takeover_in_progress", None)
        if callable(takeover) and takeover(instance):
            return  # The takeover continues the release itself, once the positions agree.
        if pending is None and not await state_store.has_opening_release_history(
            authority.deployment_instance_id
        ):
            return
        token = await host.runner_fact_observation_token(authority)
        if token.source_kind != "platform":
            return
        desired = await state_store.load_durable_desired_command(authority.deployment_instance_id)
        if desired.command_fingerprint != token.command_fingerprint:
            return
        apply_native_confirmation = False
        if pending is None:
            from custos.core.engine_protocol import EngineLifecycleAuthority

            current_lease = await host.runner_fact_opening_process_lease(authority, token)
            if (
                await asyncio.to_thread(
                    state_store.load_opening_gate_state_sync,
                    EngineLifecycleAuthority.from_verified_command(desired),
                    current_lease,
                )
                == "released"
            ):
                if not desired.command.is_papertrade_opening_start:
                    return
                apply_native_confirmation = True
        bundle = observation or await host.runner_fact_opening_bundle(instance, deployment.currency)
        inventory = bundle.inventory
        if (
            bundle.authority != authority
            or bundle.token != token
            or bundle.trading_gate != "awaiting_release"
            or inventory["scope"]["connector"] != deployment.connector
            or await host.runner_fact_observation_token(authority) != token
        ):
            return
        # A Binance account that moved between its two readings, or was read only once
        # since, neither answers nor refuses a release, and continues none.
        if deployment.connector == "binance_perpetual" and (
            inventory["native_capture"] is None
            or (pending is not None and not _opening_release_ready(host, instance))
        ):
            return
        # An in-flight Papertrade census is not evidence to refuse a signed release.
        if deployment.connector == "papertrade" and bundle.native is None:
            return
        if apply_native_confirmation:
            release = getattr(host, "release_confirmed_papertrade", None)
            if not callable(release):
                raise RunnerFactObservationRetired("Papertrade confirmation host is unavailable")
            await release(bundle, authenticator)
            return
        if pending is None:
            lease = await host.runner_fact_opening_process_lease(authority, token)
            owner = await host.runner_fact_opening_observation_owner(authority, token)
            if await host.runner_fact_observation_token(authority) != token:
                return
            await state_store.rebind_opening_release(
                process_lease=lease,
                capability_manifest=manifest,
                observation=bundle,
                observation_owner=owner,
            )
            return
        sample = bundle.native or bundle.independent
        if isinstance(sample, RiskSampleUnavailable) or sample.equity < 0:
            return
        owner = None
        if deployment.connector == "papertrade":
            owner = await host.runner_fact_opening_observation_owner(authority, token)
        try:
            await state_store.commit_refused_opening_release(
                authenticator,
                release_id=UUID(pending.command.release_id),
                capability_manifest=manifest,
                amount=_signed_decimal(sample.equity, "opening release equity", bounded=True),
                currency=sample.currency,
                observed_at=sample.observed_at,
                inventory=inventory,
                observation_owner=owner,
            )
        except RunnerOpeningReleaseAwaitingAcknowledgement:
            lease = await host.runner_fact_opening_process_lease(authority, token)
            if owner is None:
                owner = await host.runner_fact_opening_observation_owner(authority, token)
            if await host.runner_fact_observation_token(authority) != token:
                return
            await state_store.commit_acknowledged_opening_release(
                authenticator,
                release_id=UUID(pending.command.release_id),
                process_lease=lease,
                capability_manifest=manifest,
                observation=bundle,
                observation_owner=owner,
            )
    except (RunnerFactObservationRetired, RunnerOpeningReleaseAwaitingAcknowledgement):
        return
    except Exception as exc:  # noqa: BLE001 - leave the receipt pending and preserve observation
        _log.warning(
            "runner_opening_release_observation_deferred",
            deployment_instance_id=instance,
            error_type=type(exc).__name__,
        )


CONTINUITY_TIMEOUT_SECS: Final = 60.0
# The first wait lets an account that changed under the reading settle. Each reading costs
# a twelfth of the request weight its address has in a minute.
_CONTINUITY_WAITS_SECS: Final = (5.0, 15.0)


async def continue_taken_over_release(
    deployment_instance_id: UUID,
    *,
    host: RunnerFactHost,
    state_store: RunnerStateStore,
    manifest: Mapping[str, Any],
    timeout_secs: float = CONTINUITY_TIMEOUT_SECS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> UUID:
    """Continue the opening release over the running node, and return the takeover's identity.

    The commit that grants the permission also makes the deployment reduce-only. Raises
    ``RunnerStateAuthorityError`` where the account is not shown to be the released one, and
    ``TimeoutError`` where that could not be told in time.
    """
    from custos.core.reduce_only import takeover_id

    instance = str(deployment_instance_id)
    (deployment,) = (
        row for row in host.runner_fact_deployments() if row.deployment_instance_id == instance
    )
    authority = deployment.authority
    async with asyncio.timeout(timeout_secs):
        waits = iter(_CONTINUITY_WAITS_SECS)
        wait = _CONTINUITY_WAITS_SECS[-1]
        while True:
            token = await host.runner_fact_observation_token(authority)
            try:
                bundle = await host.runner_fact_opening_bundle(instance, deployment.currency)
            except RunnerFactObservationRetired:
                raise
            except Exception as error:  # noqa: BLE001 - a reading that failed is taken again
                _log.warning(
                    "live_takeover_continuity_unread",
                    deployment_instance_id=instance,
                    error_type=type(error).__name__,
                )
            else:
                if bundle.token == token and bundle.inventory["native_capture"] is not None:
                    lease = await host.runner_fact_opening_process_lease(authority, token)
                    owner = await host.runner_fact_opening_observation_owner(authority, token)
                    await state_store.rebind_opening_release(
                        process_lease=lease,
                        capability_manifest=manifest,
                        observation=bundle,
                        observation_owner=owner,
                    )
                    return takeover_id(lease)
            wait = next(waits, wait)
            await sleep(wait)


# One Binance account observation costs 181 of the 2,400 request weight its address
# has each minute. Its equity is read this often instead of at every heartbeat. A
# consumer refuses to trade on equity older than 60 seconds, so one may be missed.
VENUE_EQUITY_INTERVAL_SECS: Final[Mapping[str, float]] = {"binance_perpetual": 20.0}
# How soon an observation that found the account changing is taken again, once.
VENUE_EQUITY_REPEAT_SECS: Final = 5.0


def equity_and_position_facts(
    authority: RunnerFactAuthority,
    bundle: OpeningObservationBundle,
    sample: Any,
    inventory: Mapping[str, Any],
) -> tuple[dict[str, Any], ...]:
    """One observation's equity and positions, at the time and amount of its own sample."""

    if isinstance(sample, RiskSampleUnavailable):
        return ()
    if sample.currency != bundle.currency:
        raise RunnerFactContractError("risk sample currency differs from deployment")
    return (
        equity_snapshot(
            event_id=_scoped_event_id(authority, "equity", sample.source, sample.sample_id),
            amount=sample.equity,
            currency=sample.currency,
            observed_at=sample.observed_at,
            trading_gate=bundle.trading_gate,
            account_inventory=inventory,
        ),
        position_snapshot(
            event_id=_scoped_event_id(authority, "positions", sample.source, sample.sample_id),
            positions=sample.positions,
            observed_at=sample.observed_at,
        ),
    )


def opening_fact_plan(
    authority: RunnerFactAuthority,
    connector: str,
    bundle: OpeningObservationBundle,
    auxiliary: tuple[dict[str, Any], ...] = (),
) -> ObservabilityFactPlan:
    """The observation's facts, and the same without an inventory that does not fit."""

    from custos.core.opening_inventory_contract import unavailable_opening_inventory

    return ObservabilityFactPlan.from_facts(
        equity_and_position_facts(
            authority, bundle, bundle.native or bundle.independent, bundle.inventory
        )
        + auxiliary,
        (
            equity_and_position_facts(
                authority,
                bundle,
                bundle.independent,
                unavailable_opening_inventory(authority, connector, "wire_budget_exceeded"),
            )
            + auxiliary
            if isinstance(bundle.independent, IndependentRiskSample)
            else None
        ),
    )


# The span an independent ledger is asked for at most, less than any venue keeps.
_MAX_LEDGER_PERIOD: Final = timedelta(days=85)
_LATE_ROW_GRACE: Final = timedelta(hours=1)
# An early close waits this long, so that rows posted a little after their time are in.
_EARLY_CLOSE_WAIT: Final = timedelta(minutes=2)


# How often a followed wallet is compared with the account's income between closes.
_WALLET_WATCH_SECS: Final = 60


class LedgerProgressStore(Protocol):
    async def load_reported_through(
        self, deployment_instance_id: UUID, generation: int
    ) -> datetime | None: ...

    async def remember_first_period_end(
        self, deployment_instance_id: UUID, generation: int, through: datetime
    ) -> None: ...

    async def pending_wallet_closes(
        self, deployment_instance_id: UUID, generation: int
    ) -> list[datetime]: ...

    def advance_wallet_trail_sync(
        self,
        deployment_instance_id: UUID,
        wallet: WalletTrail,
        *,
        close_request: tuple[int, datetime] | None = None,
    ) -> bool: ...


def _next_month(moment: datetime) -> datetime:
    first = moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return (first + timedelta(days=32)).replace(day=1)


def _record_progress(
    authority: RunnerFactAuthority,
    through: datetime,
    wallet: WalletTrail | None,
    connection: sqlite3.Connection,
) -> None:
    instance = authority.deployment_instance_id
    record_reported_through(connection, instance, authority.generation, through)
    if wallet is not None:
        advance_wallet_trail(connection, instance, wallet)


class RunnerFactProductionLoop:
    def __init__(
        self,
        *,
        host: RunnerFactHost,
        emitter: RunnerFactEmitter,
        snapshot_interval_secs: float,
        period_secs: int,
        period_retry_secs: float,
        opening_release_observer: Callable[
            [RunnerFactDeployment, OpeningObservationBundle], Awaitable[None]
        ]
        | None = None,
        progress: LedgerProgressStore | None = None,
    ) -> None:
        if snapshot_interval_secs <= 0 or period_retry_secs <= 0 or period_secs < 60:
            raise ValueError("RunnerFact intervals must be positive and period_secs >= 60")
        self._host = host
        self._emitter = emitter
        self._snapshot_interval_secs = snapshot_interval_secs
        self._period_secs = period_secs
        self._period_retry_secs = period_retry_secs
        self._opening_release_observer = opening_release_observer
        # deployment_instance_id -> monotonic second from which its equity is read again.
        self._equity_due: dict[str, float] = {}
        # Deployments whose last observation is taken once more, and from when.
        self._equity_repeats: dict[str, float] = {}
        self._period_starts: dict[str, datetime] = {}
        # Calendar months whose settlement close is owed or already emitted,
        # per stream: the daemon is the only automatic producer of the close
        # Crucible's month-end completeness gate waits for.
        self._pending_month_closes: dict[str, tuple[str, datetime]] = {}
        self._emitted_month_closes: dict[str, str] = {}
        self._period_coverage_starts: dict[str, datetime] = {}
        # What survives a restart of the two maps above; None keeps them in memory only.
        self._progress = progress
        # The generation whose period each start belongs to.
        self._period_generations: dict[str, int] = {}
        # Keep the first tick across a transient storage failure at the boundary.
        self._first_ticks: dict[tuple[str, int], datetime] = {}
        # When a deployment's running period is to end, where that is before its boundary.
        # One that is not after the start of the period belongs to an earlier one.
        self._early_closes: dict[str, datetime] = {}
        self._wallet_closes: dict[tuple[str, int], set[datetime]] = {}
        # What was said of each followed wallet, by the watch and by the period close.
        self._wallet_reports: dict[RunnerFactAuthority, WalletReports] = {}
        self._wallet_reads: dict[RunnerFactAuthority, tuple[str | None, str | None]] = {}

    async def run_observability(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            deployments = tuple(self._host.runner_fact_deployments())
            active = {deployment.deployment_instance_id for deployment in deployments}
            for pending in (self._equity_due, self._equity_repeats):
                for instance in set(pending) - active:
                    del pending[instance]
            for deployment in deployments:
                if self._awaits_start(deployment):
                    continue
                await self._observe(deployment, stop, equity=self._equity_is_due(deployment))
            await self._wait_with_repeats(stop)

    def _awaits_start(self, deployment: RunnerFactDeployment) -> bool:
        """The start itself observes this deployment; until it is recorded nothing else does."""

        awaits = getattr(self._emitter, "awaits_start", None)
        return callable(awaits) and awaits(deployment.authority)

    def _equity_is_due(self, deployment: RunnerFactDeployment) -> bool:
        interval = self._equity_interval(deployment)
        due = self._equity_due.get(deployment.deployment_instance_id)
        return interval is None or due is None or time.monotonic() >= due

    @staticmethod
    def _equity_interval(deployment: RunnerFactDeployment) -> float | None:
        if deployment.authority.trading_mode == "sandbox":
            return None
        return VENUE_EQUITY_INTERVAL_SECS.get(deployment.connector)

    async def _observe(
        self,
        deployment: RunnerFactDeployment,
        stop: asyncio.Event,
        *,
        equity: bool,
        repeat: bool = False,
    ) -> None:
        instance = deployment.deployment_instance_id
        interval = self._equity_interval(deployment)
        if equity and interval is not None:
            self._equity_due[instance] = time.monotonic() + interval
            self._equity_repeats.pop(instance, None)
        observation = await self._emit_observability(deployment, equity=equity)
        if equity and interval is not None and not repeat:
            wanted = getattr(self._host, "runner_fact_opening_repeat_wanted", None)
            if callable(wanted) and wanted(instance):
                self._equity_repeats[instance] = time.monotonic() + VENUE_EQUITY_REPEAT_SECS
        if (
            observation is not None
            and not stop.is_set()
            and self._opening_release_observer is not None
        ):
            await self._opening_release_observer(deployment, observation)

    async def _wait_with_repeats(self, stop: asyncio.Event) -> None:
        """Wait out one interval, taking a changed account's observation again within it."""

        until = time.monotonic() + self._snapshot_interval_secs
        while not stop.is_set():
            instance, due = min(
                self._equity_repeats.items(), key=lambda item: item[1], default=(None, until)
            )
            if instance is None or due >= until:
                break
            await self._wait(stop, max(0.0, due - time.monotonic()))
            if stop.is_set():
                return
            self._equity_repeats.pop(instance, None)
            for deployment in tuple(self._host.runner_fact_deployments()):
                if deployment.deployment_instance_id == instance:
                    await self._observe(deployment, stop, equity=True, repeat=True)
        if not stop.is_set():
            await self._wait(stop, max(0.0, until - time.monotonic()))

    def _orders_need_attention(self, deployment_instance_id: str) -> bool:
        """Whether the host holds new exposure back for an order it cannot account for."""
        asked = getattr(self._host, "orders_needing_attention", None)
        return callable(asked) and bool(asked(deployment_instance_id))

    async def _emit_observability(
        self, deployment: RunnerFactDeployment, *, equity: bool = True
    ) -> OpeningObservationBundle | None:
        observed_at = datetime.now(UTC)
        authority = deployment.authority
        observation_token = None
        bundle = None
        try:
            observation_token = await self._host.runner_fact_observation_token(authority)
            status_reader = getattr(self._host, "get_engine_status", None)
            health_available = True
            try:
                status = (
                    await status_reader(deployment.deployment_instance_id)
                    if callable(status_reader)
                    else None
                )
            except RunnerFactObservationRetired:
                raise
            except Exception as exc:
                status = None
                health_available = False
                _log.error(
                    "runner_fact_health_snapshot_failed",
                    deployment_instance_id=deployment.deployment_instance_id,
                    error_type=type(exc).__name__,
                )
            # A deployment is registered as soon as a start attempt begins, well
            # before its engine is ready; one whose venue cannot be reached never
            # gets there. Only a ready engine may report itself online.
            try:
                ready = await self._host.deployment_ready(deployment.deployment_instance_id)
            except RunnerFactObservationRetired:
                raise
            except Exception as exc:
                ready = False
                health_available = False
                _log.error(
                    "runner_fact_readiness_snapshot_failed",
                    deployment_instance_id=deployment.deployment_instance_id,
                    error_type=type(exc).__name__,
                )
            auxiliary: tuple[dict[str, Any], ...] = (
                heartbeat(
                    event_id=_scoped_event_id(authority, "heartbeat", observed_at.isoformat()),
                    status=(
                        "online"
                        if health_available
                        and ready
                        and (status is None or status.reliable)
                        and not self._orders_need_attention(deployment.deployment_instance_id)
                        else "degraded"
                    ),
                    observed_at=observed_at,
                ),
            )
            if not equity:
                await self._emit_plan(
                    authority,
                    ObservabilityFactPlan.from_facts(auxiliary, None),
                    observation_token,
                    None,
                )
                return None
            bundle = await self._host.runner_fact_opening_bundle(
                deployment.deployment_instance_id, deployment.currency
            )
            if (
                bundle.authority != authority
                or bundle.token != observation_token
                or bundle.inventory["scope"]["connector"] != deployment.connector
            ):
                raise RunnerFactObservationRetired("opening bundle differs from its source")
            if isinstance(bundle.independent, IndependentRiskSample):
                try:
                    capital = await self._host.runner_fact_capital_snapshot(
                        deployment.deployment_instance_id, deployment.currency
                    )
                    auxiliary += (
                        _capital_basis_fact(
                            authority,
                            observed_at=datetime.now(UTC),
                            venue_equity=bundle.independent.equity,
                            snapshot=capital,
                            equity_sample=bundle.independent,
                        ),
                    )
                except Exception as exc:
                    _log.error(
                        "runner_fact_capital_snapshot_failed",
                        deployment_instance_id=deployment.deployment_instance_id,
                        error_type=type(exc).__name__,
                    )

            plan = opening_fact_plan(authority, deployment.connector, bundle, auxiliary)
        except RunnerFactObservationRetired:
            return None
        except Exception as exc:
            bundle = None
            _log.error(
                "runner_fact_risk_snapshot_failed",
                deployment_instance_id=deployment.deployment_instance_id,
                deployment_spec_id=str(authority.deployment_spec_id),
                error=str(exc),
            )
            facts = (
                heartbeat(
                    event_id=_scoped_event_id(authority, "heartbeat", observed_at.isoformat()),
                    status="degraded",
                    observed_at=observed_at,
                ),
            )
            plan = ObservabilityFactPlan.from_facts(facts, None)
        if not await self._emit_plan(authority, plan, observation_token, bundle):
            return None
        return bundle

    async def _emit_plan(
        self,
        authority: RunnerFactAuthority,
        plan: ObservabilityFactPlan,
        observation_token: RunnerFactObservationToken | None,
        bundle: OpeningObservationBundle | None,
    ) -> bool:
        try:
            current_token = await self._host.runner_fact_observation_token(authority)
            if observation_token is None or current_token != observation_token:
                return False
            if observation_token.source_kind == "platform":
                if observation_token.command_fingerprint is None:
                    raise RunnerFactObservationRetired("platform observation lost its command")
                if bundle is not None and bundle.trading_gate == "released":
                    owner = await self._host.runner_fact_opening_observation_owner(
                        authority, observation_token
                    )
                    await self._emitter.emit_observability(
                        authority,
                        plan,
                        observation_token.command_fingerprint,
                        opening_owner=owner,
                    )
                else:
                    await self._emitter.emit_observability(
                        authority, plan, observation_token.command_fingerprint
                    )
            else:
                if any(
                    fact["kind"] == "equity_snapshot"
                    and (
                        fact["account_inventory"]["status"] != "unavailable"
                        or fact["account_inventory"]["inventory_complete"]
                        or fact["trading_gate"] != "awaiting_release"
                    )
                    for fact in plan.primary
                ):
                    raise RunnerFactObservationRetired(
                        "simulation cannot claim a native opening observation"
                    )
                await self._emitter.emit(authority, plan.primary)
        except RunnerFactObservationRetired:
            return False
        except Exception as exc:
            _log.error("runner_fact_observability_enqueue_failed", error=str(exc))
            return False
        return True

    async def run_periods(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            now = datetime.now(UTC)
            active = tuple(self._host.runner_fact_deployments())
            active_keys = {deployment.authority.stream_key for deployment in active}
            self._period_starts = {
                key: value for key, value in self._period_starts.items() if key in active_keys
            }
            self._period_coverage_starts = {
                key: value
                for key, value in self._period_coverage_starts.items()
                if key in active_keys
            }
            active_wallet_keys = {
                (deployment.authority.stream_key, deployment.authority.generation)
                for deployment in active
            }
            self._first_ticks = {
                key: value for key, value in self._first_ticks.items() if key in active_wallet_keys
            }
            self._wallet_closes = {
                key: value
                for key, value in self._wallet_closes.items()
                if key in active_wallet_keys
            }
            self._pending_month_closes = {
                key: value
                for key, value in self._pending_month_closes.items()
                if key in active_keys
            }
            for deployment in active:
                if not self._awaits_start(deployment):
                    await self._close_due_period(deployment, now)
            for deployment in active:
                await self._close_pending_month(deployment)
            await self._wait(stop, self._period_retry_secs)

    def wallet_readings(self) -> dict[str, dict[str, str | None]]:
        """Report current deployments only. A replacement never inherits an earlier reading."""
        result = {}
        reason: str | None
        for deployment in self._host.runner_fact_deployments():
            authority = deployment.authority
            if deployment.connector != "binance_perpetual" or authority.trading_mode == "sandbox":
                last, reason = None, "not_followed"
            elif deployment.wallet_account_missing:
                last, reason = None, "account_not_named"
            else:
                last, reason = self._wallet_reads.get(authority, (None, "not_read_yet"))
            result[deployment.deployment_instance_id] = {"last_read_at": last, "reason": reason}
        return result

    async def run_wallet_watch(self, stop: asyncio.Event) -> None:
        """Follow every wallet that can be followed, and report what does not add up.

        A transfer that the balance explains ends the running period early, so that whoever
        waits for the money to be seen does not wait for the next boundary.
        """
        while not stop.is_set():
            active = tuple(self._host.runner_fact_deployments())
            current = {deployment.authority for deployment in active}
            for retired in self._wallet_reads.keys() - current:
                del self._wallet_reads[retired]
            for retired in self._wallet_reports.keys() - current:
                del self._wallet_reports[retired]
            for deployment in active:
                if self._awaits_start(deployment):
                    continue
                try:
                    await self._watch_wallet(deployment)
                except Exception as exc:  # noqa: BLE001 - the next round asks again
                    _log.error(
                        "runner_wallet_watch_failed",
                        deployment_instance_id=deployment.deployment_instance_id,
                        error_type=type(exc).__name__,
                    )
            await self._wait(stop, _WALLET_WATCH_SECS)

    def _is_current(self, authority: RunnerFactAuthority) -> bool:
        return any(d.authority == authority for d in self._host.runner_fact_deployments())

    def _reports_of(self, authority: RunnerFactAuthority) -> WalletReports:
        if authority not in self._wallet_reports:
            host = cast("WalletWatchHost", self._host)
            self._wallet_reports[authority] = WalletReports(
                partial(host.sign_runner_report, str(authority.deployment_instance_id)),
                clock=time.monotonic,
                now_ns=_now_ns,
            )
        return self._wallet_reports[authority]

    def _record_unavailable(
        self, authority: RunnerFactAuthority, last: str | None, reason: str | None
    ) -> None:
        # A temporary failure cannot resolve a previous explicit refusal.
        if reason not in ("venue_refused", "credential_refused"):
            self._wallet_reads[authority] = last, "read_failed"

    async def _watch_wallet(self, deployment: RunnerFactDeployment) -> None:
        host = cast("WalletWatchHost", self._host)
        instance = deployment.deployment_instance_id
        authority = deployment.authority
        if deployment.connector != "binance_perpetual" or authority.trading_mode == "sandbox":
            return
        if not self._is_current(authority):
            return
        reports = self._reports_of(authority)
        if deployment.wallet_account_missing:
            reports.observe_read(None, "account_not_named")
            return
        last, reason = self._wallet_reads.get(authority, (None, None))
        try:
            seen = await host.runner_fact_wallet(instance)
        except WalletReadRefused as exc:
            if self._is_current(authority):
                self._wallet_reads[authority] = last, exc.reason
                reports.observe_read(None, exc.reason)
            raise
        except Exception:
            if self._is_current(authority):
                self._record_unavailable(authority, last, reason)
                reports.observe_read(None, "read_failed")
            raise
        # A replaced engine can finish a read after the new one has taken over
        # the same instance. Its report and restart cursor belong to neither run now.
        if not self._is_current(authority):
            return
        if seen is None:
            self._record_unavailable(authority, last, reason)
            reports.observe_read(None, "read_failed")
            return
        if seen.read_at_ms is not None:
            # Invalid venue time must not interrupt the accounting path below.
            try:
                at = render_utc_nanos(seen.read_at_ms * 1_000_000)
            except (ValueError, OSError, OverflowError):
                self._record_unavailable(authority, last, reason)
            else:
                self._wallet_reads[authority] = at, None
        start = self._period_starts.get(deployment.authority.stream_key)
        missed = tuple(
            late
            for late in seen.late
            if start is not None and late.occurred_ms < start.timestamp() * 1000
        )
        # Said before the balance moves on: afterwards these rows are not read again.
        reports.observe(
            replace(seen, unexplained=(*seen.unexplained, *(late.row for late in missed)))
        )
        reports.observe_read(seen.read_at_ms, None)
        if any(late.transfer for late in missed):
            # Left for the period close to come across: that period says it is incomplete.
            return
        if not seen.matched:
            return
        request = None
        if seen.transferred:
            # The ledger excludes its right endpoint. A transfer the watch just
            # saw can belong to the current second, including its first instant.
            now = datetime.now(UTC)
            through = now.replace(microsecond=0)
            if now.microsecond or (
                seen.read_at_ms is not None and seen.read_at_ms >= int(through.timestamp()) * 1000
            ):
                through += timedelta(seconds=1)
            request = (authority.generation, through)
        if self._progress is not None:
            await asyncio.to_thread(
                self._progress.advance_wallet_trail_sync,
                authority.deployment_instance_id,
                seen.wallet,
                close_request=request,
            )
        if request is not None:
            self._wallet_closes.setdefault((authority.stream_key, authority.generation), set()).add(
                request[1]
            )

    def _report_rows(
        self, deployment: RunnerFactDeployment, evidence: VenueLedgerEvidence, *, last: bool
    ) -> None:
        if not evidence.unexplained_rows:
            return
        try:
            self._reports_of(deployment.authority).observe_period(
                evidence.unexplained_rows, last=last
            )
        except Exception as exc:  # noqa: BLE001 - the period does not wait for its report
            _log.error(
                "runner_wallet_period_report_failed",
                deployment_instance_id=deployment.deployment_instance_id,
                rows=[row.number for row in evidence.unexplained_rows],
                error=str(exc),
            )

    def request_period_close(self, deployment_instance_id: str) -> None:
        """End this deployment's running ledger period now, not at its boundary.

        For a movement of money that somebody waits to see reported. The next period starts
        where this one ends and ends at the usual boundary, so none is lost or counted twice.
        It is reported two minutes later, when the rows up to now have been posted. What is
        asked for in the meantime moves the end on.
        """
        self._early_closes[deployment_instance_id] = datetime.now(UTC).replace(microsecond=0)

    async def _close_due_period(self, deployment: RunnerFactDeployment, now: datetime) -> None:
        key = deployment.authority.stream_key
        instance = deployment.deployment_instance_id
        generation = deployment.authority.generation
        pending = self._wallet_closes.setdefault((key, generation), set())
        if key not in self._period_starts:
            first_tick = self._first_ticks.setdefault((key, generation), now)
            reported = None
            if self._progress is not None:
                try:
                    reported = await self._progress.load_reported_through(
                        deployment.authority.deployment_instance_id, generation
                    )
                    pending.update(
                        await self._progress.pending_wallet_closes(
                            deployment.authority.deployment_instance_id, generation
                        )
                    )
                    if reported is None and not pending and deployment.reconciliation_available:
                        # A request names work owed, never a successful observation.
                        # The ledger transaction retires it with the signed close.
                        await self._progress.remember_first_period_end(
                            deployment.authority.deployment_instance_id,
                            generation,
                            self._floor_period(first_tick) + timedelta(seconds=self._period_secs),
                        )
                except Exception as exc:
                    # Starting anywhere else would leave a hole or report a span twice.
                    _log.error(
                        "runner_fact_period_progress_unreadable",
                        deployment_instance_id=instance,
                        error_type=type(exc).__name__,
                    )
                    return
            self._first_ticks.pop((key, generation), None)
            # Either the first deadline or an earlier wallet request can survive
            # a restart before the first successful period.
            first = min(first_tick, min(pending) - timedelta(seconds=1)) if pending else first_tick
            start = self._floor_period(first) if reported is None else reported
            self._period_starts[key] = start
            self._period_coverage_starts[key] = (
                min(deployment.reconciliation_coverage_started_at or start, start)
                if reported is None
                else start
            )
            self._period_generations[key] = generation
        start = self._period_starts[key]
        period = timedelta(seconds=self._period_secs)
        # Periods end at the same boundaries wherever they start, also after an early close.
        boundary = closed_at = self._floor_period(start) + period
        pending.difference_update([end for end in pending if end <= start])
        if now < closed_at:
            asked = self._early_closes.get(instance)
            if pending:
                # Group nearby movements without letting a steady stream of
                # transfers postpone an earlier report indefinitely.
                cutoff = min(pending) + _EARLY_CLOSE_WAIT
                due = max(end for end in pending if end < cutoff)
                if asked is None or asked <= start or due < asked:
                    asked = due
            if asked is None or asked <= start or now - asked < _EARLY_CLOSE_WAIT:
                return
            closed_at = asked
        elif now - closed_at > period:
            if self._period_generations.get(key) != generation or now - start > _MAX_LEDGER_PERIOD:
                _log.error(
                    "runner_fact_period_gap_not_fabricated",
                    deployment_instance_id=instance,
                    deployment_spec_id=str(deployment.authority.deployment_spec_id),
                    missed_period_started_at=start.isoformat(),
                )
                resumed_at = self._floor_period(now)
                self._period_starts[key] = resumed_at
                self._period_coverage_starts[key] = resumed_at
                self._period_generations[key] = generation
                return
            # Nobody read the ledger at the boundaries in between. The venue still answers
            # for the whole span, so it is reported as one longer period; the next one has
            # to begin where the last one ended. A month still ends where it ends.
            boundary = closed_at = min(self._floor_period(now), _next_month(start))
            _log.warning(
                "runner_fact_period_extended",
                deployment_instance_id=instance,
                period_started_at=start.isoformat(),
                closed_at=closed_at.isoformat(),
            )
        # A row the venue posts late is waited for: at an early close until the boundary, at
        # the boundary for a while. After that the period goes out with its flows incomplete.
        if await self._close_reconciliation_period(
            deployment,
            start,
            closed_at,
            coverage_from=self._period_coverage_starts[key],
            wait_for_late_rows=now < boundary + _LATE_ROW_GRACE,
        ):
            pending.difference_update([end for end in pending if end <= closed_at])
            self._period_starts[key] = closed_at
            self._period_coverage_starts[key] = closed_at
            self._period_generations[key] = generation
            if self._note_month_boundary(key, start, closed_at):
                await self._owe_month_close(deployment)

    def _note_month_boundary(self, key: str, started_at: datetime, closed_at: datetime) -> bool:
        month_start = closed_at.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if started_at >= month_start:
            return False
        period = f"{started_at:%Y-%m}"
        if self._emitted_month_closes.get(key) == period:
            return False
        self._pending_month_closes[key] = (period, month_start)
        return True

    async def _owe_month_close(self, deployment: RunnerFactDeployment) -> None:
        """Record the owed close durably, so a stop before the next tick still emits it.

        The in-memory record below is dropped as soon as the instance stops; the
        durable one is what the stop's terminal commit reads. Failing to record it
        does not hold the close back: it is still emitted on the next tick.
        """
        authority = deployment.authority
        period, month_start = self._pending_month_closes[authority.stream_key]
        try:
            await self._emitter.owe_month_close(authority, period, month_start)
        except Exception as exc:
            _log.error(
                "runner_fact_owed_month_close_unrecorded",
                deployment_instance_id=deployment.deployment_instance_id,
                deployment_spec_id=str(authority.deployment_spec_id),
                period=period,
                error=str(exc),
            )

    async def _close_pending_month(self, deployment: RunnerFactDeployment) -> None:
        """Emit the settlement close for a month a reconciliation period has
        just crossed out of. The close is its own batch because the owner
        refuses one that does not terminate the batch it arrives in; it is
        retried every tick until the emitter takes it."""
        key = deployment.authority.stream_key
        pending = self._pending_month_closes.get(key)
        if pending is None:
            return
        period, month_start = pending
        authority = deployment.authority
        fact = settlement_period_closed(
            event_id=_scoped_event_id(authority, "settlement_period", period),
            period=period,
            closed_at=month_start,
        )
        try:
            await self._emitter.emit(authority, (fact,))
        except Exception as exc:
            _log.error(
                "runner_fact_month_close_failed",
                deployment_instance_id=deployment.deployment_instance_id,
                deployment_spec_id=str(authority.deployment_spec_id),
                period=period,
                error=str(exc),
            )
            return
        del self._pending_month_closes[key]
        self._emitted_month_closes[key] = period

    async def _close_reconciliation_period(
        self,
        deployment: RunnerFactDeployment,
        started_at: datetime,
        closed_at: datetime,
        *,
        coverage_from: datetime | None = None,
        wait_for_late_rows: bool = False,
    ) -> bool:
        authority = deployment.authority
        period = f"{started_at:%Y%m%dT%H%M%SZ}_{closed_at:%Y%m%dT%H%M%SZ}"
        try:
            if not deployment.reconciliation_available:
                _log.warning(
                    "runner_fact_reconciliation_unavailable",
                    deployment_instance_id=deployment.deployment_instance_id,
                    deployment_spec_id=str(authority.deployment_spec_id),
                    trading_mode=authority.trading_mode,
                )
                return True
            evidence = await self._host.runner_fact_venue_ledger(
                deployment.deployment_instance_id,
                coverage_from or started_at,
                closed_at,
            )
            owned = None
            if isinstance(evidence, OwnedOkxLedgerEvidence):
                owned = evidence
                owned.owner.assert_current()
                evidence = owned.evidence
            if not self._is_current(authority):
                raise RunnerFactObservationRetired("deployment changed during ledger collection")
            waits = evidence.cash_flows_may_settle and wait_for_late_rows
            self._report_rows(deployment, evidence, last=not waits)
            if waits:
                _log.warning(
                    "runner_fact_period_waits_for_cash_flows",
                    deployment_instance_id=deployment.deployment_instance_id,
                    period=period,
                )
                return False
            if (
                evidence.venue == "OKX"
                or getattr(deployment, "venue", None) == "OKX"
                or getattr(deployment, "connector", None) in {"okx", "okx_perpetual"}
            ) and authority.trading_mode in {"testnet", "live"}:
                if owned is None:
                    raise RunnerFactContractError("normal OKX ledger requires its owned evidence")
            snapshot_id = _scoped_event_id(
                authority, "venue_ledger_snapshot", evidence.venue, period
            )
            snapshot_facts = venue_ledger_snapshot_facts(
                snapshot_id=snapshot_id,
                venue=evidence.venue,
                sub_account=evidence.sub_account,
                source=evidence.source,
                watermark=evidence.watermark,
                coverage_from=evidence.coverage_from,
                observed_through=evidence.observed_through,
                completeness=evidence.completeness,
                balances=evidence.balances,
                positions=evidence.positions,
                fills=evidence.fills,
                fees=evidence.fees,
                cash_flows=evidence.cash_flows,
            )
            batches = [(fact,) for fact in snapshot_facts]
            if evidence.cash_inventory is not None and not getattr(
                deployment, "valuation_checkpoint_available", False
            ):
                raise RunnerFactContractError(
                    "cash inventory requires valuation checkpoint capability"
                )
            if getattr(deployment, "valuation_checkpoint_available", False):
                if (
                    evidence.valuation_collection_started_at is None
                    or evidence.venue_wallet_balances is None
                    or evidence.valuation_positions is None
                ):
                    raise RunnerFactContractError(
                        "required valuation checkpoint evidence is missing"
                    )
                checkpoint_inventory = None
                checkpoint_positions: list[dict[str, Any]] = []
                if evidence.cash_inventory is not None:
                    internal_equity, inventory = await self._host.runner_fact_cash_snapshot(
                        deployment.deployment_instance_id, deployment.currency
                    )
                    internal_assets = {row["asset"]: row for row in inventory}
                    venue_assets = {row["asset"]: row for row in evidence.cash_inventory}
                    if len(internal_assets) != len(inventory) or len(venue_assets) != len(
                        evidence.cash_inventory
                    ):
                        raise RunnerFactContractError("cash checkpoint repeats an asset")
                    checkpoint_inventory = []
                    for asset in sorted(set(internal_assets) | set(venue_assets)):
                        internal_asset = internal_assets.get(asset)
                        venue_asset = venue_assets.get(asset)
                        if venue_asset is None:
                            raise RunnerFactContractError(
                                "cash asset has no independent venue price"
                            )
                        checkpoint_inventory.append(
                            {
                                "asset": asset,
                                "internal_quantity": internal_asset["quantity"]
                                if internal_asset
                                else "0",
                                "venue_quantity": venue_asset["quantity"],
                                "internal_mark_price": internal_asset["mark_price"]
                                if internal_asset
                                else venue_asset["mark_price"],
                                "common_mark_price": venue_asset["mark_price"],
                            }
                        )
                else:
                    (
                        internal_equity,
                        internal_positions,
                    ) = await self._host.runner_fact_valuation_snapshot(
                        deployment.deployment_instance_id, deployment.currency
                    )
                    internal_by_instrument = {
                        str(row["instrument"]): row for row in internal_positions
                    }
                    venue_by_instrument = {
                        str(row["instrument"]): row for row in evidence.valuation_positions
                    }
                    if len(internal_by_instrument) != len(internal_positions) or len(
                        venue_by_instrument
                    ) != len(evidence.valuation_positions):
                        raise RunnerFactContractError(
                            "valuation checkpoint positions must have unique instruments"
                        )
                    for instrument in sorted(
                        set(internal_by_instrument) | set(venue_by_instrument)
                    ):
                        internal = internal_by_instrument.get(instrument)
                        venue_position = venue_by_instrument.get(instrument)
                        if venue_position is None:
                            raise RunnerFactContractError(
                                "internal position has no owner-observed venue mark"
                            )
                        common_mark = venue_position["mark_price"]
                        checkpoint_positions.append(
                            {
                                "instrument": instrument,
                                "currency": deployment.currency,
                                "internal_quantity": (
                                    internal["quantity"] if internal is not None else "0"
                                ),
                                "internal_avg_entry_price": (
                                    internal["avg_entry_price"]
                                    if internal is not None
                                    else common_mark
                                ),
                                "internal_mark_price": (
                                    internal["mark_price"] if internal is not None else common_mark
                                ),
                                "venue_quantity": venue_position["quantity"],
                                "venue_avg_entry_price": venue_position["avg_entry_price"],
                                "common_mark_price": common_mark,
                            }
                        )
                checkpoint_id = _scoped_event_id(
                    authority, "valuation_checkpoint", evidence.venue, period
                )
                batches.append(
                    (
                        valuation_checkpoint(
                            event_id=checkpoint_id,
                            checkpoint_id=checkpoint_id,
                            venue_snapshot_id=snapshot_id,
                            venue=evidence.venue,
                            currency=deployment.currency,
                            venue_watermark=evidence.watermark,
                            collection_started_at=evidence.valuation_collection_started_at,
                            observed_at=evidence.observed_through,
                            internal_equity=internal_equity,
                            venue_wallet_balance=evidence.venue_wallet_balances.get(
                                deployment.currency, "0"
                            )
                            if evidence.cash_inventory is not None
                            else evidence.venue_wallet_balances[deployment.currency],
                            positions=checkpoint_positions,
                            cash_inventory=checkpoint_inventory,
                        ),
                    ),
                )
            # A checkpoint can await another reading after the initial collection.
            if not self._is_current(authority):
                raise RunnerFactObservationRetired("deployment changed during ledger valuation")
            # One write commits the transfer report, ledger, and restart cursor.
            if self._progress is not None:
                transfer = period_transfer(deployment, evidence, started_at, closed_at, snapshot_id)
                if transfer is not None:
                    batches.append((transfer,))
            batches.append(
                (
                    reconciliation_period_closed(
                        event_id=_scoped_event_id(authority, "reconciliation_period", period),
                        period=period,
                        period_started_at=started_at,
                        closed_at=closed_at,
                        venue_snapshots=({"venue": evidence.venue, "snapshot_id": snapshot_id},),
                    ),
                ),
            )
            record: dict[str, Any] = {}
            if self._progress is not None:
                record["record"] = partial(
                    _record_progress, authority, closed_at, evidence.wallet_trail
                )
            if owned is not None:
                capture = owned.owner.freeze_group(
                    authority, owned.account_binding, owned.raw_window.content_digest, batches
                )
                await self._emitter.emit_ledger_group(authority, capture, **record)
            else:
                await self._emitter.emit_group(authority, tuple(batches), **record)
            return True
        except Exception as exc:
            _log.error(
                "runner_fact_period_close_failed",
                deployment_instance_id=deployment.deployment_instance_id,
                deployment_spec_id=str(authority.deployment_spec_id),
                period=period,
                error=str(exc),
            )
            return False

    def _floor_period(self, value: datetime) -> datetime:
        seconds = int(value.timestamp())
        return datetime.fromtimestamp(seconds - seconds % self._period_secs, UTC)

    @staticmethod
    async def _wait(stop: asyncio.Event, seconds: float) -> None:
        try:
            await asyncio.wait_for(stop.wait(), timeout=seconds)
        except TimeoutError:
            pass
