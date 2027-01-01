"""NT process orchestration + ExecutionEngineAdapter CEX/NT implementation
(target: design for three, implement one).

Two hosts satisfy ExecutionEngineProtocol:
- SandboxSimulationHost: deterministic sandbox execution simulator.
- NtTradingNodeHost: real NautilusTrader host. deploy dispatches on
  spec.trading_mode: sandbox (real-time data + locally simulated execution),
  testnet (real Binance exec on Binance Demo Trading), and live (real exchange,
  gated by verified artifact, credential, promotion and local live admission).

NautilusTrader is an optional runtime (`nautilus` extra, Python 3.12+). This
module import-guards it so the reconciler can import SandboxSimulationHost on a base install
without NT; NtTradingNodeHost.deploy fails fast if NT is missing.
"""

from __future__ import annotations

import asyncio
import functools
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from inspect import isawaitable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from custos.core.engine_lifecycle import takes_a_position_over
from custos.core.engine_protocol import (
    ActivatedEngineArtifactV1,
    ConnectivityState,
    EngineDependencyUnavailable,
    EngineDeploymentRefused,
    EngineFlattenNotAdmitted,
    EngineFlattenUnfinished,
    EngineLifecycleAuthority,
    EngineNodeHolder,
    EngineReadinessChecks,
    EngineReadyReceipt,
    EngineStatus,
    EngineStopBoundary,
    EngineStopUnprotected,
    EngineTerminalEvent,
    OrderSnapshot,
    PositionSnapshot,
    StopBoundaryValuation,
)
from custos.core.execution_reservation_store import (
    PlatformOpeningGate,
    PlatformReservationStore,
    RunnerOpeningGateClosed,
)
from custos.core.fallback_breaker import FallbackBreaker, FallbackBreakerConfig
from custos.core.log import get_logger
from custos.core.native_runtime_bundle import PAPERTRADE_HOLD_PROFILES
from custos.core.okx_ledger_binding import (
    LedgerCredentialResolver,
    OkxLedgerObservationOwner,
    OkxLedgerOwnerRetired,
    OkxLedgerOwnerSlot,
    ResolvedOkxLedgerOwner,
)
from custos.core.opening_observation import ObservationClockUnreliable
from custos.core.order_reservation_boundary import RunnerReservationBoundary
from custos.core.platform_opening_observation import PapertradeOpeningRead
from custos.core.platform_process_fence import PlatformProcessLease
from custos.core.platform_process_identity import PlatformFenceError
from custos.core.runner_control import ControlRefused
from custos.core.runner_fact import (
    SUPPORTED_CURRENCIES,
    RunnerCapabilityReceipt,
    RunnerFactAuthority,
    RunnerFactContractError,
    RunnerFactEmitter,
    RunnerStateAuthorityError,
    RunnerStateStore,
    StartEquity,
    _canonical_json_bytes,
    declared_runtime_image_digest,
    runner_fact_event_id,
)
from custos.core.runner_fact_producer import (
    OwnedOkxLedgerEvidence,
    RunnerCapitalBasisSnapshot,
    RunnerFactDeployment,
    RunnerFactEventBridge,
    RunnerFactObservationRetired,
    RunnerFactObservationToken,
    RunnerRuntimeLogPort,
    VenueLedgerEvidence,
    opening_fact_plan,
    strategy_signal_metadata,
)
from custos.core.runtime_log_fact import RunnerRuntimeLogEmitter, RuntimeLogRedactor
from custos.core.standing_reports import StandingReports
from custos.core.toolkit_identity import (
    RuntimeToolkitIdentity,
    ToolkitConsistency,
    build_identity_of,
    judge,
    observe_runtime_toolkit_identity,
)
from custos.core.utc_time import render_utc_nanos
from custos.core.venue_proxy import VenueProxy
from custos.core.wallet_watch import WalletObservation
from custos.engines.nautilus.binance_account_uid import (
    BinanceAccountUidError,
    BinanceAccountUids,
    specified_account_uid,
)
from custos.engines.nautilus.binance_ledger import BinanceVenueLedgerSource
from custos.engines.nautilus.binance_leverage_check import (
    LEVERAGE_MISMATCH,
    LeverageCheck,
    LeverageFinding,
    leverage_reader,
    needs_leverage_check,
)
from custos.engines.nautilus.binance_opening_inventory import (
    BinanceInventoryScope,
    BinanceOpeningAccountInventory,
    BinanceOpeningInventoryCollector,
)
from custos.engines.nautilus.cancel_discipline import CancelDiscipline, PartitionGate
from custos.engines.nautilus.native_opening_inventory import (
    NativeInventoryScope,
    NativeOpeningAccountInventory,
    NativeOpeningInventoryCollector,
    NativeRuntimeArtifactIdentity,
)
from custos.engines.nautilus.opening_inventory import (
    InventoryAccountScope,
    InventoryUnavailable,
    OpeningAccountInventory,
)
from custos.engines.nautilus.order_watch import OrderIssue, OrderWatch
from custos.engines.nautilus.papertrade_platform_opening import (
    PapertradeClosedOpening,
    PapertradeTargetCredentialInvalid,
    registered_native_strategy_id,
)
from custos.engines.nautilus.platform_account_identity import PlatformExecutionProcessFence
from custos.engines.nautilus.portfolio_snapshot import (
    NautilusPortfolioSnapshot,
    NautilusPortfolioSnapshotProvider,
)
from custos.engines.nautilus.settlement import settlement_currency_for_pairs
from custos.engines.nautilus.sodex_opening_inventory import SodexOpeningInventoryCollector
from custos.engines.nautilus.strategy_event_forwarding import StrategyEventForwarder
from custos.engines.nautilus.strategy_run_declaration import (
    confirm_reconciliation_at_start,
    declare_run,
)
from custos.engines.nautilus.strategy_trading_scope import require_authorized_trading_scope
from custos.engines.nautilus.venues import (
    venue_for_connector,
    venue_module_name_for,
    venue_module_name_for_venue,
)

if TYPE_CHECKING:
    from custos.core.runner_command_intake import VerifiedRunnerCommand
    from custos.core.runner_command_runtime import RunnerCredentialResolverV1


class ExternalSourceLineageUnavailable(RuntimeError):
    """A source order event could not be durably attributed on this host."""


try:
    from nautilus_trader.adapters.sandbox import SandboxExecutionClientFactory
    from nautilus_trader.common import Environment, LoggerConfig, LogLevel
    from nautilus_trader.live import LiveExecutionEngineConfig, LiveNode, NodeState
    from nautilus_trader.model import ClientId, PriceType, TraderId
except ImportError:  # nautilus extra absent (audit / paper install) — deploy fails fast
    SandboxExecutionClientFactory = None
    Environment = None
    LoggerConfig = None
    LogLevel = None
    LiveExecutionEngineConfig = None
    LiveNode = None
    NodeState = None
    TraderId = None
    PriceType = None
    ClientId = None

__all__ = ["SandboxSimulationHost", "NtTradingNodeHost"]

# Three bracketed readings fit well inside it when the venue answers normally.
_BINANCE_OPENING_READ_SECS = 15.0
_log = get_logger("custos.nautilus_host")

_DEFAULT_STARTING_BALANCES = ["10_000 USDT"]
_STOP_TIMEOUT_SECS = 30.0
# After the graceful stop times out the run task is cancelled; a run that does not
# end within this bound either may still be running, and is reaped in the background.
_REAP_TIMEOUT_SECS = 10.0
# Why a stop that keeps its positions may be confirmed without the stops that cover them:
# the order gate lets no order out at all, and nothing but a release, which a node that is
# being stopped does not get, would change that.
_PROTECTION_OUT_OF_REACH = frozenset({"opening_gate_superseded", "awaiting_opening_release"})
# Nautilus's continuous open-order check, off by default. It is what settles an
# order the venue says it does not have: after this many misses it asks for the
# order directly and, still missing, marks it rejected. Its threshold leaves an
# order alone for five seconds after any local action on it, and the cancel
# discipline never re-cancels a not-found order, so the check gets to decide.
_OPEN_CHECK_INTERVAL_SECS = 10.0
_OPEN_CHECK_MISSING_RETRIES = 3
# How often a running deployment looks at the orders it cannot account for.
_ORDER_WATCH_INTERVAL_SECS = 1.0
_STANDING_REPORT_INTERVAL_SECS = 10.0

# Venues this runner can execute, per trading mode. Kept NT-free so admission can
# query capability on a base install, and kept in sync with the venue-config modules'
# wired connectors by a drift-guard test (test_nt_venue_wiring.py).
#
# Capability declarations mirror the native venue modules. Runtime approval,
# signed deployment promotion, credentials and risk policy are checked separately
# before any live node is constructed.
_SANDBOX_VENUES = frozenset(
    {"binance", "binance_perpetual", "sodex", "sodex_perpetual", "okx", "okx_perpetual"}
)
_TESTNET_VENUES = frozenset(
    {"binance", "binance_perpetual", "sodex", "sodex_perpetual", "okx", "okx_perpetual"}
)
_LIVE_VENUES = frozenset(
    {"binance", "binance_perpetual", "sodex", "sodex_perpetual", "okx", "okx_perpetual"}
)
_VENUES_BY_MODE: dict[str, frozenset[str]] = {
    "sandbox": _SANDBOX_VENUES,
    "testnet": _TESTNET_VENUES,
    "live": _LIVE_VENUES,
}


def _venue_module_for(connector: str):
    """The venue-config module for a connector.

    Imported here rather than at module scope: each venue module imports
    NautilusTrader at its top, and this module has to stay importable on a base
    install so admission can answer capability questions without the nautilus extra.
    """
    from importlib import import_module

    return import_module(f"custos.engines.nautilus.{venue_module_name_for(connector)}")


def _venue_dust_counts_as_flat(venue: str) -> bool:
    """Whether the venue a holding is on exempts dust; a venue nothing wires exempts none."""
    module_name = venue_module_name_for_venue(venue)
    if module_name is None:
        return False
    from importlib import import_module

    return import_module(f"custos.engines.nautilus.{module_name}").dust_counts_as_flat() is True


@dataclass(frozen=True, slots=True)
class _DeploymentIdentity:
    """The spec fields this host routes on, read once.

    A DeploymentSpec arrives as a plain dict, and every reader of it used to normalise
    for itself -- six readings of the instance id, six of the mode, two derivations of
    the settlement currency. Readings that disagree are not a style problem: the venue
    a deployment trades on reaches the wire inside signed facts, so a second reader
    that answered differently would sign a claim the first reader knew to be false.

    Built after ``EngineLifecycleAuthority`` has validated the identity and the mode,
    so nothing here re-parses or re-defaults them.
    """

    instance_id: str
    spec_id: str
    trading_mode: str
    connector: str
    venue: str
    pairs: tuple[str, ...]
    settlement_currency: str


def _sodex_settlement_currency(spec: dict) -> str:
    from custos.engines.nautilus.venue_config import venue_options

    options = venue_options(
        spec, {"wallet_address", "sodex_account_id", "margin_mode", "settlement_currency"}
    )
    currency = options.get("settlement_currency")
    if not isinstance(currency, str) or currency.upper() not in SUPPORTED_CURRENCIES:
        raise ValueError(
            "SoDEX requires an explicit supported nautilus_config.venue.settlement_currency"
        )
    return currency.upper()


def _deployment_identity(spec: dict, authority: EngineLifecycleAuthority) -> _DeploymentIdentity:
    connector = str(spec["connector"])
    pairs = tuple(str(pair) for pair in (spec.get("pairs") or []))
    if connector in {"binance", "okx", "sodex"}:
        for pair in pairs:
            normalized = pair.replace("/", "-").replace("_", "-")
            parts = normalized.split("-")
            if len(parts) == 2 and parts[0].upper() not in SUPPORTED_CURRENCIES:
                raise ValueError("spot base asset is not supported by the signed ledger")
    return _DeploymentIdentity(
        instance_id=str(authority.deployment_instance_id),
        spec_id=str(authority.deployment_spec_id),
        trading_mode=authority.trading_mode,
        connector=connector,
        venue="PAPERTRADE" if connector == "papertrade" else venue_for_connector(connector),
        pairs=pairs,
        # Derived here rather than at each use: the guards read it at startup and the
        # facts carry it, and a deployment that settles in no single currency has no
        # equity figure for either of them.
        settlement_currency=(
            _sodex_settlement_currency(spec)
            if connector.startswith("sodex")
            else "USDC"
            if connector == "papertrade"
            else settlement_currency_for_pairs(pairs)
        ),
    )


# Substrings that flag an exception message as potentially carrying credential
# material (NT config repr, adapter auth errors) — such messages are redacted
# before logging so a raw key can never reach the log (non-custodial red line 0.1).
_CREDENTIAL_HINTS = (
    "api_key",
    "api_secret",
    "api_passphrase",
    "passphrase",
    "secret",
    "authorization",
)


@dataclass(slots=True)
class _SeenOfRun:
    """What the host saw of a run that its state no longer says once it is over."""

    # It was Running.
    up: bool = False
    # It satisfied every readiness check once, without which no order gate is released.
    ready: bool = False


@dataclass(frozen=True, slots=True)
class _NodeRuntime:
    """What the host keeps of one running node.

    ``run_async`` takes ownership of the node: the cache, the portfolio and the
    control handle have to be captured before the run begins, and reaching for them
    through the node afterwards raises. Everything downstream reads them from here.

    ``strategies`` is what the host handed to the node rather than what the node
    reports back -- 2.0 exposes no trader to enumerate. ``reconciliation_enabled``
    is likewise what the host asked the builder for: 2.0 has no read-back for it,
    which is recorded in the plan as a narrowing of what readiness can prove.
    """

    node: object
    task: asyncio.Task
    handle: object
    cache: object
    portfolio: object
    strategies: tuple
    reconciliation_enabled: bool
    recovered_opening_fact_bridge: RunnerFactEventBridge | None = None
    seen: _SeenOfRun = field(default_factory=_SeenOfRun)
    # Orders wait for a signed opening release, and a restart is settled with the account.
    opens_under_release: bool = False

    @property
    def is_running(self) -> bool:
        """Whether the node reached Running, which is where nautilus puts it once
        the trader has started -- and therefore once the connect and reconciliation
        phases have passed."""
        state = getattr(self.handle, "state", None)
        running = NodeState is not None and state == NodeState.RUNNING
        if running:
            self.seen.up = True
        return running

    @property
    def has_run(self) -> bool:
        """Whether the run is or was Running, as far as anybody here looked while it was.

        The one evidence that its cache holds what the venue holds, and that its strategy
        was started. Nautilus enters that state from Starting only, in the same step in
        which the start-up reconciliation has returned and the trader has started, and
        does not enter it once a stop was asked for. The states after it do not say
        whether it was passed, so a run nobody saw there counts as one that never was."""
        return self.is_running or self.seen.up


@dataclass(frozen=True, slots=True)
class ExternalSignalRuntimeScope:
    """The non-live signal scope of one currently running deployment."""

    authority: EngineLifecycleAuthority
    allowed_instruments: frozenset[str]
    authorized_leverage: int


@dataclass(frozen=True, slots=True)
class ExternalSourceRuntimeScope:
    """Venue-specific target scope of one active non-live signal subscriber."""

    authority: EngineLifecycleAuthority
    connector: str
    allowed_pairs: frozenset[str]
    authorized_leverage: int


@dataclass(frozen=True, slots=True)
class _ShutdownPolicy:
    position_policy: str
    confirmation_timeout_secs: float


def _shutdown_policy_from_spec(spec: dict) -> _ShutdownPolicy:
    raw = spec.get("shutdown_policy")
    if raw is None:
        # Compatibility is deliberately non-liquidating. Canonical testnet input
        # must opt into flattening, while legacy/live specs preserve exposure.
        return _ShutdownPolicy(position_policy="preserve", confirmation_timeout_secs=30.0)
    if hasattr(raw, "model_dump"):
        raw = raw.model_dump(mode="python")
    if not isinstance(raw, dict):
        raise RuntimeError("shutdown policy must be an object")
    if set(raw) != {"schema_version", "position_policy", "confirmation_timeout_secs"}:
        raise RuntimeError("shutdown policy field set differs from V1")
    version = raw.get("schema_version")
    position_policy = str(raw.get("position_policy") or "")
    timeout = raw.get("confirmation_timeout_secs")
    if version != 1 or position_policy not in {"preserve", "flatten"}:
        raise RuntimeError("shutdown policy V1 is invalid")
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 120:
        raise RuntimeError("shutdown confirmation timeout must be 1..=120 seconds")
    return _ShutdownPolicy(
        position_policy=position_policy,
        confirmation_timeout_secs=float(timeout),
    )


def _environment_for_mode(trading_mode: str) -> object:
    """The nautilus environment a custos trading mode runs in.

    2.0 offers BACKTEST / SANDBOX / LIVE, and custos has sandbox / testnet / live.
    The distinction nautilus draws is where matching happens, not whether the money
    is real: sandbox fills locally, so it is SANDBOX, while testnet places real
    orders against a test endpoint and is therefore LIVE, with the endpoint chosen
    by the adapter's own environment setting.
    """
    if trading_mode == "sandbox":
        return Environment.SANDBOX
    return Environment.LIVE


def _logger_config(spec: dict) -> object:
    """The node's logger config at the spec's requested level."""
    requested = str(spec.get("log_level", "INFO")).upper()
    level = getattr(LogLevel, requested, None)
    if level is None:
        raise RuntimeError(f"log level {requested!r} is not a nautilus level")
    return LoggerConfig(stdout_level=level)


def _apply_nautilus_knobs(builder, nautilus_cfg: dict):
    """Apply the operator-tunable startup knobs the spec carries.

    Same keys as before, so an existing spec keeps working; only the builder methods
    behind them are new. An absent key falls through to the nautilus default.
    """
    knobs = (
        ("timeout_connection", builder.with_timeout_connection),
        ("timeout_reconciliation", builder.with_timeout_reconciliation),
        ("timeout_portfolio", builder.with_timeout_portfolio),
        ("timeout_disconnection", builder.with_timeout_disconnection_secs),
        ("reconciliation_lookback_mins", builder.with_reconciliation_lookback_mins),
    )
    for key, apply in knobs:
        if key in nautilus_cfg:
            builder = apply(nautilus_cfg[key])
    return builder


def _exec_engine_config(trading_mode: str) -> object | None:
    """The execution engine config a real venue runs with; the sandbox keeps the default."""
    if trading_mode == "sandbox":
        return None
    return LiveExecutionEngineConfig(
        open_check_interval_secs=_OPEN_CHECK_INTERVAL_SECS,
        open_check_open_only=True,
        open_check_missing_retries=_OPEN_CHECK_MISSING_RETRIES,
    )


def _add_exec_client(builder, name: str, factory, config, trading_mode: str):
    """Register the execution client under the shape its mode requires.

    A locally matched venue is registered as simulated; a real endpoint, testnet or
    live, goes through the ordinary path.
    """
    if trading_mode == "sandbox":
        return builder.add_simulated_exec_client(name, factory, config)
    return builder.add_exec_client(name, factory, config)


def _sanitize_exception(exc: Exception) -> dict:
    """Structured, credential-safe fields for logging an exception.

    If the message looks like it could embed credential material, drop it and
    keep only the exception type — a raw key must never be logged.
    """
    msg = str(exc)
    if any(hint in msg.lower() for hint in _CREDENTIAL_HINTS):
        return {
            "error_type": type(exc).__name__,
            "error": "<redacted: contained credential material>",
        }
    return {"error_type": type(exc).__name__, "error": msg}


def _safe_okx_deployment_error(error: Exception, credential: dict) -> Exception:
    secrets = tuple(
        value
        for key in ("api_key", "api_secret", "api_passphrase")
        if isinstance(value := credential.get(key), str) and value
    )
    try:
        message = RuntimeLogRedactor(secrets).message(str(error) or type(error).__name__)
    except Exception:  # noqa: BLE001 - an unsafe message never escapes this boundary
        message = "OKX deployment failed"
    if any(secret in message for secret in secrets):
        message = "OKX deployment failed"
    if isinstance(error, EngineDeploymentRefused):
        return EngineDeploymentRefused(
            error.reason_code, message.removeprefix(error.reason_code + ": ")
        )
    if isinstance(error, EngineDependencyUnavailable):
        return EngineDependencyUnavailable(message)
    if isinstance(error, TimeoutError):
        return TimeoutError(message)
    if isinstance(error, OkxLedgerOwnerRetired):
        return OkxLedgerOwnerRetired(message)
    return RuntimeError(message)


def _cached_order(cache, client_order_id: str):
    """The cached order of this id, or None. ``ClientOrderId`` compares by its text."""
    from nautilus_trader.model import ClientOrderId

    return cache.order(ClientOrderId(client_order_id))


def _order_is_closed(cache, client_order_id: str) -> bool:
    order = _cached_order(cache, client_order_id)
    return order is not None and bool(order.is_closed)


def _base_fill_quantity(cache, instrument_id: str, quantity: str) -> str:
    from nautilus_trader.model import InstrumentId

    instrument = cache.instrument(InstrumentId.from_str(instrument_id))
    if instrument is None or bool(instrument.is_inverse):
        raise RuntimeError("fill requires a known linear instrument")
    multiplier = Decimal(str(instrument.multiplier))
    if not multiplier.is_finite() or multiplier <= 0:
        raise RuntimeError("fill instrument multiplier is invalid")
    return str(Decimal(quantity) * multiplier)


class SandboxSimulationHost:
    """Deterministic sandbox execution simulator.

    It exercises artifact activation, credential resolution, lifecycle durability,
    readiness, and RunnerFact publication without connecting to a venue. Admission
    restricts it to signed ``sandbox`` commands and canonical supported connectors.
    Testnet and live always require ``NtTradingNodeHost``.

    It satisfies ExecutionEngineProtocol so the lifecycle supervisor can take it
    as a dependency and admission can reject supports_trading_mode straight away.
    It answers one method beyond that protocol — the offline lane's attachment
    query, which is declared on OfflineEngine.
    """

    def __init__(self) -> None:
        self._lifecycle_authorities: dict[str, EngineLifecycleAuthority] = {}

    async def deploy(
        self,
        spec: dict,
        credential: dict,
        artifact: ActivatedEngineArtifactV1,
    ) -> str:
        deployment_instance_id = str(spec.get("deployment_instance_id") or "")
        self._lifecycle_authorities[deployment_instance_id] = EngineLifecycleAuthority.from_spec(
            spec
        )
        _log.info(
            "sandbox_simulation_engine_deployed",
            deployment_instance_id=deployment_instance_id,
            artifact_activation_id=artifact.activation_id,
        )
        return f"container-{deployment_instance_id}"

    async def reconfigure(self, spec: dict) -> None:
        _log.info(
            "sandbox_simulation_engine_reconfigured",
            deployment_instance_id=spec.get("deployment_instance_id"),
        )

    async def stop(self, deployment_instance_id: str) -> None:
        self._lifecycle_authorities.pop(deployment_instance_id, None)
        _log.info(
            "sandbox_simulation_engine_stopped",
            deployment_instance_id=deployment_instance_id,
        )

    async def stop_at_boundary(self, deployment_instance_id: str) -> EngineStopBoundary:
        """Stop the simulation; it has no account to value at the boundary.

        The simulator publishes its configured starting capital rather than a
        valuation of anything, so a stop never confirms an equity.
        """
        requested_at = datetime.now(UTC)
        was_running = deployment_instance_id in self._lifecycle_authorities
        await self.stop(deployment_instance_id)
        return EngineStopBoundary(
            stop_requested_at=requested_at,
            node_was_running=was_running,
            stopped_gracefully=True,
            run_task_failed=False,
            reaped=True,
            stop_effective_at=datetime.now(UTC),
            valuation=None,
            valuation_failure="valuation_unavailable",
        )

    def attached(self, deployment_instance_id: str) -> bool:
        # The simulation lives in this process, so what it is holding is exactly
        # what this process deployed and has not stopped.
        return deployment_instance_id in self._lifecycle_authorities

    async def deployment_ready(self, deployment_instance_id: str) -> bool:
        # Nothing to wait for: the simulation is in-process and has no venue state to
        # reconcile, so a deployed instance is a ready one. It answers rather than
        # leaving the question unanswered, which would have the exposure guard record
        # the whole sandbox lane as an engine that cannot report readiness.
        return deployment_instance_id in self._lifecycle_authorities

    def supports_trading_mode(self, mode: str) -> bool:
        # This host is an explicit local simulation boundary. It may exercise the
        # full lifecycle in sandbox, but must never claim a real-venue mode.
        return mode == "sandbox"

    def supports_venue(self, venue: str, mode: str) -> bool:
        return venue.lower() in _VENUES_BY_MODE.get(mode.lower(), frozenset())

    async def get_open_notional(self, deployment_instance_id: str) -> Decimal:
        # The simulator holds no positions, so its observed exposure is exactly zero.
        return Decimal("0")

    async def check_engine_connected(self, deployment_instance_id: str) -> ConnectivityState:
        # The in-process simulator has no external connection to lose.
        return ConnectivityState(
            data_connected=True, exec_connected=True, checked_at_epoch_s=time.time()
        )

    async def flatten_positions(self, deployment_instance_id: str, reason: str) -> None:
        # Stub holds no positions — flatten is a no-op, logged so the breaker's
        # trip is still observable on a paper/sim runner.
        _log.info(
            "sandbox_simulation_positions_flattened",
            deployment_instance_id=deployment_instance_id,
            reason=reason,
        )

    async def get_positions(self, deployment_instance_id: str) -> list[PositionSnapshot]:
        # Stub holds no positions — the snapshot publisher sees an empty list.
        return []

    async def get_orders(self, deployment_instance_id: str) -> list[OrderSnapshot]:
        return []

    async def get_engine_status(self, deployment_instance_id: str) -> EngineStatus:
        # Stub is always healthy with zero exposure; every money field is a
        # Decimal so the money-invariant guard on EngineStatus stays green.
        return EngineStatus(
            phase="running",
            position_count=0,
            order_count=0,
            open_notional=Decimal("0"),
            peak_equity=Decimal("0"),
            current_equity=Decimal("0"),
            drawdown_pct=Decimal("0"),
        )

    async def wait_ready(
        self,
        authority: EngineLifecycleAuthority,
        *,
        timeout_secs: float,
    ) -> EngineReadyReceipt:
        stored = self._lifecycle_authorities.get(str(authority.deployment_instance_id))
        if stored != authority:
            raise RuntimeError("sandbox simulation lifecycle authority is not deployed")
        return EngineReadyReceipt.from_authority(
            authority,
            checks=EngineReadinessChecks.all_ready(),
            ready_at_ns=time.time_ns(),
        )

    async def wait_terminal(
        self,
        authority: EngineLifecycleAuthority,
    ) -> EngineTerminalEvent:
        await asyncio.Event().wait()
        raise AssertionError("sandbox simulation terminal wait unexpectedly returned")


class NtTradingNodeHost:
    """Real NautilusTrader host for Binance sandbox / testnet / live deployments.

    deploy assembles a TradingNode (Binance data + an execution client chosen by
    spec.trading_mode) and runs it in a background asyncio task so the reconcile
    loop is never blocked. stop tears the node down gracefully with a bounded
    timeout.

    non-custodial red line 0.1: the decrypted credential is used only to build the
    NT data-client config and is never stored on the host, logged, or published.

    Signed observations are opt-in: pass a RunnerFact emitter and capability
    receipt to wire the message-bus bridge. Deployment commands are the only
    NATS input; execution facts leave through the signed RunnerFact outbox.
    """

    def __init__(
        self,
        *,
        tenant_id: str | None = None,
        runner_id: str | None = None,
        runner_fact_emitter: RunnerFactEmitter | None = None,
        capability_receipt: RunnerCapabilityReceipt | None = None,
        portfolio_snapshot_provider: NautilusPortfolioSnapshotProvider | None = None,
        runner_safety_boundary_factory: Callable[[dict], object] | None = None,
        venue_proxy: VenueProxy | None = None,
        venue_account_uids: BinanceAccountUids | None = None,
        source_inbox_path: Path | None = None,
        native_runtime_artifact_identity: NativeRuntimeArtifactIdentity | None = None,
        platform_process_fence: PlatformExecutionProcessFence | None = None,
        state_store: RunnerStateStore | None = None,
        state_root: Path | None = None,
        ledger_credential_resolver: LedgerCredentialResolver | None = None,
        papertrade_stop_credential_resolver: RunnerCredentialResolverV1 | None = None,
        runtime_toolkit_identity: Callable[
            [], RuntimeToolkitIdentity
        ] = observe_runtime_toolkit_identity,
    ) -> None:
        # deployment_instance_id -> its running node and the state captured with it.
        # Never holds credentials.
        self._active_nodes: dict[str, _NodeRuntime] = {}
        # deployment_instance_id -> why its observations stopped being trustworthy.
        # An event sink that failed leaves a fact unrecorded or a reservation held,
        # and the rust dispatch discards what the callback raised, so this is the
        # only place that failure can still reach anyone.
        self._event_forwarding_failures: dict[str, str] = {}
        self._lifecycle_authorities: dict[str, EngineLifecycleAuthority] = {}
        self._okx_ledger_slots: dict[str, OkxLedgerOwnerSlot] = {}
        self._state_store = state_store
        # Where the runner keeps what outlives it. Without one no strategy is given a
        # place for the checkpoint of its protective stops.
        self._state_root = state_root
        self._ledger_credential_resolver = ledger_credential_resolver
        self._papertrade_stop_credential_resolver = papertrade_stop_credential_resolver
        # deployment_instance_id -> signed fact scope plus independent venue ledger adapter.
        self._runner_fact_contexts: dict[str, tuple[RunnerFactDeployment, object | None]] = {}
        self._opening_inventory_providers: dict[
            str,
            SodexOpeningInventoryCollector
            | NativeOpeningInventoryCollector
            | BinanceOpeningInventoryCollector
            | InventoryUnavailable,
        ] = {}
        self._native_runtime_artifact_identity = native_runtime_artifact_identity
        self._opening_observation_epochs: dict[str, int] = {}
        import threading

        self._opening_observation_lock = threading.RLock()
        self._opening_observation_thread_id = threading.get_ident()
        self._opening_observation_fences = {}
        self._opening_fact_reads: dict[str, tuple[RunnerFactObservationToken, asyncio.Task]] = {}
        self._papertrade_opening_reads: dict[str, PapertradeOpeningRead] = {}
        self._runner_safety_boundaries: dict[str, RunnerReservationBoundary] = {}
        # Local requests can arrive after the old node left and before its
        # replacement is visible, even after the replacement read the store.
        self._pending_reduce_only: dict[str, UUID] = {}
        # A real venue credential scope represents one account-level order/position
        # stream. Two active deployment nodes on the same scope would both observe and
        # mutate the same net position while claiming instance-scoped facts. Sandbox
        # nodes have independent simulated accounts and intentionally do not participate.
        self._execution_account_partitions: dict[str, tuple[str, str]] = {}
        self._platform_process_fence = platform_process_fence
        self._platform_process_leases: dict[str, PlatformProcessLease] = {}
        self._papertrade_opening: tuple[str, PapertradeClosedOpening] | None = None
        self._papertrade_runtimes: dict[str, PapertradeClosedOpening] = {}
        self._platform_start_lock = asyncio.Lock()
        # Decimal equity high-water mark per instance so get_engine_status can
        # report drawdown percentage over time. Never a float (red line 0.4).
        self._peak_equity: dict[str, Decimal] = {}
        # deployment_instance_id -> the currency this deployment settles in, derived from
        # its pairs at deploy. The guards below read equity, and equity only has one
        # answer once a currency is named: a funded account holds several at once, so
        # without this they go unreliable on any real account and fail closed.
        self._settlement_currencies: dict[str, str] = {}
        self._shutdown_policies: dict[str, _ShutdownPolicy] = {}
        # Instances whose node is being stopped. Such a node still holds the
        # runner, but only until its stop completes. The stop releases the node, however
        # its run ends; no stop leaves the instance here once it is over.
        self._stopping: set[str] = set()
        # Instances whose run ended before the flatten of its stop was confirmed.
        self._unfinished_flattens: set[str] = set()
        # Instances whose run ended while a stop that keeps the positions waited for them
        # to be covered by stops. Known for as long as this process lives.
        self._unprotected_preserves: set[str] = set()
        # Instances whose last stop that keeps the positions ended without being confirmed:
        # it gave up, failed, was cancelled or could not read the venue. A reading that
        # shows the cover settles nothing on its own while orders that add risk may still
        # fill. Settled only by a later stop of the run that is confirmed, by a flatten of
        # it that finds nothing held, or by a new run that is ready. While it is unsettled
        # and no run is on, the stop counts as unprotected.
        self._uncovered_preserves: set[str] = set()
        # Released deployments whose new node may send nothing yet, a cancel included: the
        # position it found has not been shown to be the one the runner recorded.
        self._takeovers: set[str] = set()
        # The dust a preserving stop last said it does not wait for, and the holdings a
        # strategy called dust that the runner did not find too small, per instance, so a
        # poll says each once.
        self._dust_left_said: dict[str, tuple[frozenset[str], frozenset[str]]] = {}
        # Instances whose last run was stopped before it had read anything of the venue.
        self._stopped_unread: set[str] = set()
        self._stop_timeout_secs = _STOP_TIMEOUT_SECS
        self._reap_timeout_secs = _REAP_TIMEOUT_SECS
        # deployment_instance_id -> the background reap of a run that outlived its
        # cancellation. Present only while the node may still be running.
        self._pending_reaps: dict[str, asyncio.Future[datetime]] = {}
        # deployment_instance_id -> the stop under way. Every caller waits on this
        # one task, and a caller that is cancelled only stops waiting: the shutdown
        # policy it started runs to its own end instead of beginning again.
        self._stops_in_flight: dict[str, asyncio.Task[EngineStopBoundary]] = {}
        self._shutdown_poll_secs = 0.2
        self._shutdown_stable_polls = 3
        self._shutdown_close_retry_secs = 2.0
        # Containment runs inside a supervision tick (10s by default), so its
        # confirmation has to finish well inside one and never outlive it.
        self._containment_confirm_secs = 5.0
        self._containment_retry_secs = 2.0
        # The most a stop waits for the toolkit log it signs once more. The outbox
        # write is local and takes milliseconds; a stuck store must not hold back
        # the cancels, the flatten and the node stop that come after it.
        self._stop_sign_timeout_secs = 2.0
        # One bit per instance: has containment ever been confirmed on this node.
        # It is what separates "we closed it and it stayed closed" from "we have
        # never seen anything here", which look identical in the cache. Cleared
        # with the node, because the instance id outlives it and the next
        # generation must answer that question with its own evidence.
        self._containment_confirmed: set[str] = set()
        # What each venue said about each safety-path cancel, per instance, and the
        # request allowance of each account partition. Held here rather than in the
        # stop or containment coroutine, which the guard cancels every tick.
        self._cancel_disciplines: dict[str, CancelDiscipline] = {}
        # What each running node cannot account for among its orders, and the task asking.
        self._order_watches: dict[str, OrderWatch] = {}
        # What compares the account's leverage with the signed one as the last run started.
        # It outlives a run that it ended, to say why.
        self._leverage_findings: dict[str, LeverageFinding] = {}
        self._partition_gates: dict[tuple[str, str], PartitionGate] = {}
        self._safety_clock: Callable[[], float] = time.monotonic
        # deployment_instance_id -> the unpriced dust last signed as a runtime log, so
        # the log says when it changes rather than on every valuation it blocks.
        self._signed_unpriced_dust: dict[str, tuple[tuple[str, str, str], ...]] = {}
        # deployment_instance_id -> the dust read just before its node was released:
        # what a stop leaves behind, asked for once the node is gone.
        self._dust_at_stop: dict[str, list[dict[str, str | None]] | None] = {}
        self._runtime_logs: RunnerRuntimeLogPort | None = None
        # deployment_instance_id -> the toolkit difference of its current deployment
        # and that deployment's attempt id, until its runtime log is signed.
        self._unsigned_toolkit_differences: dict[str, tuple[ToolkitConsistency, str]] = {}
        self._tenant_id = tenant_id
        self._runner_id = runner_id
        self._runner_fact_emitter = runner_fact_emitter
        self._capability_receipt = capability_receipt
        self._runner_safety_boundary_factory = runner_safety_boundary_factory
        self._venue_proxy = venue_proxy
        # The accounts the start check read in this process, by key.
        self._venue_account_uids = venue_account_uids
        self._source_inbox_path = Path(source_inbox_path) if source_inbox_path is not None else None
        self._source_order_inbox: object | None = None
        self._source_lineage_faults: set[str] = set()
        self._runtime_toolkit_identity = runtime_toolkit_identity
        # Receivers of every order and position event, given the instance they
        # belong to. Installed after the safety and fact sinks, and never a source
        # of anything this host decides.
        self._observation_sinks: (
            tuple[Callable[[str, Any], None], Callable[[str, Any], None]] | None
        ) = None
        self._portfolio_snapshot_provider = portfolio_snapshot_provider or (
            NautilusPortfolioSnapshotProvider(
                price_type_mid=PriceType.MID if PriceType else None,
                price_type_last=PriceType.LAST if PriceType else None,
                dust_counts_as_flat=_venue_dust_counts_as_flat,
            )
        )

    @staticmethod
    def _ensure_nt_available() -> None:
        if LiveNode is None:
            raise RuntimeError(
                "NautilusTrader not installed — install `custos-runner[nautilus]` "
                "(needs Python 3.12+) to run NtTradingNodeHost"
            )

    def supports_trading_mode(self, mode: str) -> bool:
        return mode in {"sandbox", "testnet", "live"}

    async def replace_okx_ledger_owner(
        self,
        store: RunnerStateStore,
        authority: EngineLifecycleAuthority,
        resolver: LedgerCredentialResolver,
    ) -> ResolvedOkxLedgerOwner:
        instance = str(authority.deployment_instance_id)
        previous = self._okx_ledger_slots.get(instance)
        if previous is not None:
            previous.retire("replaced")
        slot = OkxLedgerOwnerSlot()
        self._okx_ledger_slots[instance] = slot
        try:
            return await slot.replace(store, authority, resolver)
        except BaseException:
            slot.retire("failed")
            if self._okx_ledger_slots.get(instance) is slot:
                self._okx_ledger_slots.pop(instance)
            raise

    def _retire_okx_ledger_slot(self, instance: str, reason: str) -> None:
        slot = self._okx_ledger_slots.get(instance)
        self._retire_captured_okx_ledger_slot(instance, slot, reason)

    def _retire_captured_okx_ledger_slot(
        self, instance: str, slot: OkxLedgerOwnerSlot | None, reason: str
    ) -> None:
        if slot is not None:
            slot.retire(reason)
            if self._okx_ledger_slots.get(instance) is slot:
                self._okx_ledger_slots.pop(instance)

    def add_observation_sinks(
        self,
        *,
        order: Callable[[str, Any], None],
        position: Callable[[str, Any], None],
    ) -> None:
        """Hand every later deployment's order and position events to these, too.

        A sink runs inside the strategy's callback, and one that raises marks the
        deployment's status unreliable -- which fails it closed. Whoever passes
        these has to make sure they never raise.
        """

        self._observation_sinks = (order, position)

    def supports_venue(self, venue: str, mode: str) -> bool:
        if venue.lower() == "papertrade":
            from custos_toolkit.contracts.engine_profile import ENGINE_PROFILE_ID

            return (
                mode.lower() == "live"
                and ENGINE_PROFILE_ID in PAPERTRADE_HOLD_PROFILES
                and self._platform_process_fence is not None
                and self._native_runtime_artifact_identity is not None
                and self._venue_proxy is None
                and self._runner_fact_emitter is not None
                and self._capability_receipt is not None
                and self._runner_safety_boundary_factory is not None
                and bool(self._tenant_id and self._runner_id)
            )
        return venue.lower() in _VENUES_BY_MODE.get(mode.lower(), frozenset())

    def _claim_execution_account_partition(self, spec: dict, identity: _DeploymentIdentity) -> None:
        if identity.trading_mode == "sandbox":
            return
        instance_id = identity.instance_id
        scope = spec.get("credential_scope")
        if isinstance(scope, dict):
            scope_id = str(scope.get("scope_id") or "").strip()
        else:
            scope_id = str(getattr(scope, "scope_id", "") or "").strip()
        if not scope_id:
            raise RuntimeError(
                "real-venue deployment requires instance and credential-scope identity"
            )
        partition = (identity.trading_mode, scope_id)
        conflicting_instance = next(
            (
                owner
                for owner, owned_partition in self._execution_account_partitions.items()
                if owner != instance_id and owned_partition == partition
            ),
            None,
        )
        if conflicting_instance is not None:
            raise RuntimeError(
                "credential scope already has an active testnet/live deployment instance"
            )
        self._execution_account_partitions[instance_id] = partition

    def _release_execution_account_partition(self, deployment_instance_id: str) -> None:
        lease = self._platform_process_leases.get(deployment_instance_id)
        if lease is not None:
            lease.close()
            self._platform_process_leases.pop(deployment_instance_id)
        self._execution_account_partitions.pop(deployment_instance_id, None)

    def _partition_gate(self, deployment_instance_id: str, budget) -> PartitionGate:
        """The gate of the account this instance trades on, made on first use.

        A sandbox instance has no real account, so it is its own partition.
        """
        partition = self._execution_account_partitions.get(
            deployment_instance_id, ("sandbox", deployment_instance_id)
        )
        gate = self._partition_gates.get(partition)
        if gate is None:
            gate = self._partition_gates[partition] = PartitionGate(budget, self._safety_clock)
        return gate

    def _new_cancel_discipline(self, deployment_instance_id: str, venue) -> CancelDiscipline:
        return CancelDiscipline(
            deployment_instance_id=deployment_instance_id,
            classify=venue.cancel_rejection_kind,
            partition=self._partition_gate(deployment_instance_id, venue.safety_request_budget()),
            clock=self._safety_clock,
        )

    def _new_order_watch(
        self,
        deployment_instance_id: str,
        *,
        cache,
        discipline: CancelDiscipline,
        boundary: object | None,
        ledger: object | None,
        strategy: object,
    ) -> OrderWatch:
        lookup = getattr(ledger, "order_standing", None)

        def adds_exposure(order: Any) -> bool:
            runtime = self._active_nodes.get(deployment_instance_id)
            return runtime is None or bool(
                self._risk_increasing_orders(deployment_instance_id, runtime, [order])
            )

        def hold(held: bool) -> None:
            tell = getattr(boundary, "hold_new_exposure", None)
            if callable(tell):
                tell(held)
            self._tell_strategy_of_hold(boundary, strategy, held)

        return OrderWatch(
            deployment_instance_id=deployment_instance_id,
            discipline=discipline,
            clock=self._safety_clock,
            cached_order=functools.partial(_cached_order, cache),
            adds_exposure=adds_exposure,
            hold=hold,
            report=functools.partial(self._sign_order_issue, deployment_instance_id),
            lookup=lookup if callable(lookup) else None,
        )

    async def _watch_orders(self, deployment_instance_id: str, runtime: _NodeRuntime) -> None:
        """Tend the node's open order questions until its run ends.

        Nothing is asked while a stop is under way: it withdraws what may add exposure by
        itself, and what it could not withdraw it reports by itself."""
        watch = self._order_watches[deployment_instance_id]
        strategy = runtime.strategies[0]
        while self._active_nodes.get(deployment_instance_id) is runtime:
            await asyncio.sleep(_ORDER_WATCH_INTERVAL_SECS)
            if deployment_instance_id in self._stopping:
                continue
            try:
                unowned = getattr(strategy, "unowned_entry_orders", None)
                if callable(unowned):
                    watch.unowned_at_start(unowned())
                filled = getattr(strategy, "take_unfollowed_fills", None)
                if callable(filled):
                    for order_id, instrument_id in filled():
                        watch.unfollowed_fill(str(order_id), str(instrument_id))
                await watch.tick(
                    self._canceler(runtime.strategies), list(runtime.cache.orders_inflight())
                )
            except Exception as exc:  # noqa: BLE001 - the next round asks again
                _log.error(
                    "nt_order_watch_failed",
                    deployment_instance_id=deployment_instance_id,
                    error_type=type(exc).__name__,
                )

    def _start_order_watch(self, deployment_instance_id: str, watch: OrderWatch) -> None:
        runtime = self._active_nodes[deployment_instance_id]
        self._order_watches[deployment_instance_id] = watch
        tending = asyncio.create_task(self._watch_orders(deployment_instance_id, runtime))

        def ended(_task: object) -> None:
            tending.cancel()
            if self._order_watches.get(deployment_instance_id) is watch:
                del self._order_watches[deployment_instance_id]

        runtime.task.add_done_callback(ended)

    async def _report_standing(self, deployment_instance_id: str, runtime: _NodeRuntime) -> None:
        """Report what keeps the run from adding exposure, and its positions without a stop.

        Only while the run trades: what a start or a stop does on its way is no finding.
        """
        reports = StandingReports(
            functools.partial(self._sign_standing, deployment_instance_id),
            clock=self._safety_clock,
        )
        asked = [getattr(row, "unprotected_positions", None) for row in runtime.strategies]
        ask = [unprotected for unprotected in asked if callable(unprotected)]
        if len(ask) != len(asked):
            # Built on an earlier toolkit. Not known is not the same as protected.
            _log.warning(
                "nt_strategy_does_not_report_its_stops",
                deployment_instance_id=deployment_instance_id,
            )
        while self._active_nodes.get(deployment_instance_id) is runtime:
            await asyncio.sleep(_STANDING_REPORT_INTERVAL_SECS)
            if (
                deployment_instance_id in self._stopping
                or self.takeover_in_progress(deployment_instance_id)
                or not runtime.seen.ready
            ):
                continue
            for observe in (
                lambda: reports.observe_exposure(
                    self.new_exposure_refusals(deployment_instance_id)
                    if deployment_instance_id in self._runner_safety_boundaries
                    else ()
                ),
                lambda: reports.observe_protection(
                    [row for unprotected in ask for row in unprotected()]
                ),
            ):
                try:
                    observe()
                except Exception as exc:  # noqa: BLE001 - the next round asks again
                    _log.error(
                        "nt_standing_report_failed",
                        deployment_instance_id=deployment_instance_id,
                        error_type=type(exc).__name__,
                    )

    def _start_standing_reports(self, deployment_instance_id: str) -> None:
        runtime = self._active_nodes[deployment_instance_id]
        reporting = asyncio.create_task(self._report_standing(deployment_instance_id, runtime))
        runtime.task.add_done_callback(lambda _task: reporting.cancel())

    def _sign_standing(self, deployment_instance_id: str, **report: Any) -> None:
        """Put the report on the signed log; a deployment without one has the local log only."""
        logs = self._runtime_log()
        context = self._runner_fact_contexts.get(deployment_instance_id)
        if logs is not None and context is not None:
            authority = context[0].authority
            logs.emit_sync(authority, correlation_id=authority.deployment_instance_id, **report)

    def orders_needing_attention(self, deployment_instance_id: str) -> tuple[OrderIssue, ...]:
        """The orders this deployment cannot account for and holds new exposure back for.

        The heartbeat reads it: a deployment that has any reports itself degraded, which is
        what reaches the people who watch it."""
        watch = self._order_watches.get(deployment_instance_id)
        return () if watch is None else watch.issues

    def _sign_order_issue(self, deployment_instance_id: str, issue: OrderIssue) -> None:
        """Put the issue on the signed log. Its failure is said here and changes nothing."""
        logs = self._runtime_log()
        context = self._runner_fact_contexts.get(deployment_instance_id)
        if logs is None or context is None:
            return
        authority = context[0].authority
        try:
            logs.emit_sync(
                authority,
                level="ERROR",
                component="custos.orders",
                message="order_needs_attention",
                structured_fields={
                    "client_order_id": issue.client_order_id,
                    "instrument_id": issue.instrument_id,
                    "reason": issue.reason,
                    "new_exposure": issue.new_exposure,
                    "action": issue.action,
                },
                correlation_id=runner_fact_event_id(
                    authority.stream_key,
                    "order_needs_attention",
                    issue.client_order_id,
                    issue.reason,
                ),
            )
        except Exception as exc:  # noqa: BLE001 - the hold and the heartbeat stand without it
            _log.error(
                "nt_order_attention_fact_failed",
                deployment_instance_id=deployment_instance_id,
                error_type=type(exc).__name__,
            )

    def _report_leverage(self, deployment_instance_id: str, finding: LeverageFinding) -> None:
        """Say on both logs why the start ended. A fact that fails is said here only."""
        # Keep only a sanitized finding after a run, never the reader or its credential.
        self._leverage_findings[deployment_instance_id] = finding
        mismatch = finding.reason_code == LEVERAGE_MISMATCH
        level = "ERROR" if mismatch else "WARN"
        read_at = datetime.fromtimestamp(finding.read_at_ms / 1000, UTC)
        fields = {
            "instrument": finding.symbol,
            "signed_leverage": str(finding.signed_leverage),
            "account_leverage": (
                None if finding.account_leverage is None else str(finding.account_leverage)
            ),
            "read_at": read_at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        }
        (_log.error if mismatch else _log.warning)(
            f"nt_{finding.reason_code}",
            deployment_instance_id=deployment_instance_id,
            detail=finding.detail,
            **fields,
        )
        logs = self._runtime_log()
        context = self._runner_fact_contexts.get(deployment_instance_id)
        if logs is None or context is None:
            return
        authority = context[0].authority
        try:
            logs.emit_sync(
                authority,
                level=level,
                component="custos.leverage",
                message=finding.reason_code,
                structured_fields=fields,
                correlation_id=runner_fact_event_id(
                    authority.stream_key,
                    finding.reason_code,
                    finding.symbol,
                    str(finding.read_at_ms),
                ),
            )
        except Exception as exc:  # noqa: BLE001 - the start ends the same way without it
            _log.error(
                "nt_leverage_fact_failed",
                deployment_instance_id=deployment_instance_id,
                error_type=type(exc).__name__,
            )

    def _cancel_discipline(self, deployment_instance_id: str) -> CancelDiscipline:
        """The discipline deploy registered with this node.

        A node assembled outside deploy has none; it gets one that classifies no
        refusal and has no request budget, which is the most conservative there is.
        """
        discipline = self._cancel_disciplines.get(deployment_instance_id)
        if discipline is None:
            discipline = self._cancel_disciplines[deployment_instance_id] = CancelDiscipline(
                deployment_instance_id=deployment_instance_id,
                classify=lambda _reason: None,
                partition=self._partition_gate(deployment_instance_id, None),
                clock=self._safety_clock,
            )
        return discipline

    def node_holder(self) -> EngineNodeHolder | None:
        """The instance whose node holds this runner, if any (see EngineNodeCapacity).

        A node whose run has already ended no longer holds the runner, even before
        its done-callback has removed it from the registry.
        """
        if self._papertrade_opening is not None:
            instance, _ = self._papertrade_opening
            return EngineNodeHolder(
                deployment_instance_id=instance,
                releasing=False,
                generation=self._deployed_generation(instance),
            )
        for instance in self._platform_process_leases:
            return EngineNodeHolder(
                deployment_instance_id=instance,
                releasing=instance in self._stopping,
                generation=self._deployed_generation(instance),
            )
        for instance, runtime in self._active_nodes.items():
            if not runtime.task.done():
                return EngineNodeHolder(
                    deployment_instance_id=instance,
                    releasing=instance in self._stopping,
                    generation=self._deployed_generation(instance),
                )
        return None

    def _deployed_generation(self, instance: str) -> int | None:
        """The generation deployed for the instance, None until its authority is known."""
        authority = self._lifecycle_authorities.get(instance)
        return authority.generation if authority is not None else None

    def external_signal_runtime_scope(
        self, deployment_instance_id: str
    ) -> ExternalSignalRuntimeScope:
        """Read signal limits from the active node's already-checked strategy.

        This does not authenticate a webhook sender or enable intake. Deploy has
        checked the strategy's declared trading scope against its desired spec;
        only the command coordinator can establish the signed-lane provenance.
        """
        runtime = self._active_nodes.get(deployment_instance_id)
        authority = self._lifecycle_authorities.get(deployment_instance_id)
        if (
            runtime is None
            or authority is None
            or deployment_instance_id in self._stopping
            or runtime.task.done()
            or not runtime.is_running
        ):
            raise RuntimeError("external signal scope requires a running deployment")
        if str(authority.deployment_instance_id) != deployment_instance_id:
            raise RuntimeError("external signal scope differs from deployment identity")
        if authority.trading_mode not in {"sandbox", "testnet"}:
            raise RuntimeError("external signal scope refuses live deployment")
        if len(runtime.strategies) != 1:
            raise RuntimeError("external signal scope requires exactly one strategy")
        strategy = runtime.strategies[0]
        if not callable(getattr(strategy, "receive_external_signal", None)) or not callable(
            getattr(strategy, "drop_pending_entries", None)
        ):
            raise RuntimeError("strategy has no external signal and containment interface")
        config = strategy.config
        trading = config.trading
        if str(trading.connector) != "okx_perpetual":
            raise RuntimeError("external signal scope requires OKX perpetual")
        instrument_ids = tuple(str(value) for value in config.external_order_instrument_ids)
        if not instrument_ids or any(not value.endswith("-SWAP.OKX") for value in instrument_ids):
            raise RuntimeError("external signal scope has no OKX perpetual instruments")
        return ExternalSignalRuntimeScope(
            authority=authority,
            allowed_instruments=frozenset(value.removesuffix(".OKX") for value in instrument_ids),
            authorized_leverage=int(trading.leverage),
        )

    async def request_external_risk_flatten(self, authority: EngineLifecycleAuthority) -> int:
        """Drop queued entries, then request containment for the same active node.

        The result counts removed in-memory entries only. It does not confirm an
        exchange fill or release the durable inbox's flat-confirmation fence.
        """
        instance_id = str(authority.deployment_instance_id)
        scope = self.external_signal_runtime_scope(instance_id)
        if scope.authority != authority:
            raise RuntimeError("external risk authority differs from active deployment")
        strategy = self._active_nodes[instance_id].strategies[0]
        try:
            removed = strategy.drop_pending_entries()
        except Exception as error:  # noqa: BLE001 — closing remains the first safety duty
            await self.flatten_positions(instance_id, "external_signal_risk")
            raise RuntimeError("external risk pending-entry removal failed") from error
        await self.flatten_positions(instance_id, "external_signal_risk")
        return removed

    def queue_external_signal(self, authority: EngineLifecycleAuthority, signal: object) -> bool:
        """Hand a bounded signal to the active strategy on the host event loop.

        Success means only that the in-memory queue accepted it. The next bar
        may expire or refuse it; this method reports no order or fill fact.
        """
        instance_id = str(authority.deployment_instance_id)
        scope = self.external_signal_runtime_scope(instance_id)
        if scope.authority != authority:
            raise RuntimeError("external signal authority differs from active deployment")
        pair = getattr(signal, "pair", None)
        if not isinstance(pair, str) or f"{pair}-SWAP" not in scope.allowed_instruments:
            raise RuntimeError("external signal pair differs from active deployment")
        strategy = self._active_nodes[instance_id].strategies[0]
        if strategy.receive_external_signal(signal) is not True:
            raise RuntimeError("active strategy refused the external signal")
        return True

    def external_source_runtime_scope(
        self, deployment_instance_id: str
    ) -> ExternalSourceRuntimeScope:
        """Read a subscriber's scope from an already admitted running strategy."""
        runtime = self._active_nodes.get(deployment_instance_id)
        authority = self._lifecycle_authorities.get(deployment_instance_id)
        if (
            runtime is None
            or authority is None
            or deployment_instance_id in self._stopping
            or runtime.task.done()
            or not runtime.is_running
        ):
            raise RuntimeError("external source scope requires a running deployment")
        if str(authority.deployment_instance_id) != deployment_instance_id:
            raise RuntimeError("external source scope differs from deployment identity")
        if deployment_instance_id in self._source_lineage_faults:
            raise ExternalSourceLineageUnavailable("external source order lineage unavailable")
        if authority.trading_mode not in {"sandbox", "testnet"}:
            raise RuntimeError("external source scope refuses live deployment")
        if len(runtime.strategies) != 1:
            raise RuntimeError("external source scope requires exactly one strategy")
        strategy = runtime.strategies[0]
        if not callable(getattr(strategy, "receive_external_signal", None)) or not callable(
            getattr(strategy, "drop_pending_entries", None)
        ):
            raise RuntimeError("strategy has no external source and containment interface")
        trading = strategy.config.trading
        connector = str(trading.connector)
        if connector not in {"okx_perpetual", "binance_perpetual"}:
            raise RuntimeError("external source scope requires an admitted perpetual connector")
        allowed_pairs = frozenset(str(pair) for pair in trading.pairs)
        if not allowed_pairs or not strategy.config.external_order_instrument_ids:
            raise RuntimeError("external source scope has no configured instruments")
        return ExternalSourceRuntimeScope(
            authority=authority,
            connector=connector,
            allowed_pairs=allowed_pairs,
            authorized_leverage=int(trading.leverage),
        )

    def queue_external_source_signal(
        self, authority: EngineLifecycleAuthority, signal: object
    ) -> bool:
        """Queue an already bounded source intent; this is not an order receipt."""
        instance_id = str(authority.deployment_instance_id)
        scope = self.external_source_runtime_scope(instance_id)
        if scope.authority != authority:
            raise RuntimeError("external source authority differs from active deployment")
        pair = getattr(signal, "pair", None)
        if not isinstance(pair, str) or pair not in scope.allowed_pairs:
            raise RuntimeError("external source pair differs from active deployment")
        if any(
            getattr(signal, field, None) is not None
            for field in ("amount", "investment_type", "order_price_offset", "signal_token")
        ) or getattr(signal, "order_type", None) not in (None, "market"):
            raise RuntimeError("external source amount or order override is not admitted")
        strategy = self._active_nodes[instance_id].strategies[0]
        if strategy.receive_external_signal(signal) is not True:
            raise RuntimeError("active strategy refused the external source signal")
        return True

    async def request_external_source_flatten(
        self, authority: EngineLifecycleAuthority, *, risk_action: str | None = None
    ) -> int:
        """Drop queued entries and request containment without claiming venue flatness."""
        if risk_action not in (None, "FLATTEN"):
            raise RuntimeError("external source risk action is unsupported")
        instance_id = str(authority.deployment_instance_id)
        scope = self.external_source_runtime_scope(instance_id)
        if scope.authority != authority:
            raise RuntimeError("external source authority differs from active deployment")
        reason = "external_source_risk" if risk_action == "FLATTEN" else "external_source_flat"
        strategy = self._active_nodes[instance_id].strategies[0]
        try:
            removed = strategy.drop_pending_entries()
        except Exception as error:  # noqa: BLE001 — flatten is still required
            await self.flatten_positions(instance_id, reason)
            raise RuntimeError("external source pending-entry removal failed") from error
        await self.flatten_positions(instance_id, reason)
        return removed

    def external_source_flat_reader(self, authority: EngineLifecycleAuthority) -> object | None:
        """Return only this signed testnet deployment's independent REST reader."""
        instance_id = str(authority.deployment_instance_id)
        scope = self.external_source_runtime_scope(instance_id)
        if scope.authority != authority:
            raise RuntimeError("external flat reader differs from active deployment")
        if authority.trading_mode != "testnet":
            return None
        context = self._runner_fact_contexts.get(instance_id)
        if (
            context is None
            or context[1] is None
            or not callable(getattr(context[1], "observe_flat", None))
        ):
            raise RuntimeError("independent external flat reader is unavailable")
        return context[1]

    async def external_source_flat_local_clear(
        self, authority: EngineLifecycleAuthority, pair: str
    ) -> bool:
        """Veto a venue-flat claim while the local node still owns exposure or orders."""
        instance_id = str(authority.deployment_instance_id)
        scope = self.external_source_runtime_scope(instance_id)
        if scope.authority != authority or pair not in scope.allowed_pairs:
            raise RuntimeError("external flat local scope differs from active deployment")
        runtime = self._active_nodes[instance_id]
        boundary = self._runner_safety_boundaries.get(instance_id)
        if boundary is None:
            return False
        positions, orders = self._open_venue_state(runtime)
        if positions or orders:
            return False
        exposure = await boundary.exposure_snapshot()
        return exposure.reserved_notional == 0 and exposure.open_exposure == 0

    async def external_source_compare_known_fills(
        self,
        authority: EngineLifecycleAuthority,
        delivery_id: str,
        *,
        coverage_from: datetime,
        closed_at: datetime,
    ):
        """Compare one target with this signed testnet account's independent ledger."""
        if authority.trading_mode != "testnet":
            raise RuntimeError("source venue fill comparison requires testnet")
        instance_id = str(authority.deployment_instance_id)
        scope = self.external_source_runtime_scope(instance_id)
        if scope.authority != authority or self._source_inbox_path is None:
            raise RuntimeError("source venue fill comparison differs from active deployment")
        provider = self.external_source_flat_reader(authority)
        if provider is None or not callable(getattr(provider, "collect", None)):
            raise RuntimeError("independent source venue ledger is unavailable")

        from custos.engines.nautilus.external_target_inbox import ExternalTargetInbox
        from custos.engines.nautilus.external_target_venue_fill_match import (
            compare_known_order_fills,
        )

        if self._source_order_inbox is None:
            self._source_order_inbox = ExternalTargetInbox(self._source_inbox_path)
        target = await asyncio.to_thread(
            self._source_order_inbox.target_execution, authority, delivery_id
        )
        if target is None or target.connector != scope.connector:
            raise RuntimeError("source target differs from active venue scope")
        evidence = await provider.collect(coverage_from, closed_at)
        if self.external_source_runtime_scope(instance_id) != scope:
            raise RuntimeError("source venue scope changed during fill comparison")
        return compare_known_order_fills(target, evidence, closed_at=closed_at)

    def _require_the_only_node(self, deployment_instance_id: str) -> None:
        """Refuse a second node in this runner process.

        Nautilus 2.0 supports one concurrent live node per process. Its message bus,
        registries and channel senders are installed thread-locally for the thread
        driving the node, while the logger, logging worker and Tokio runtime are
        process-wide, so two nodes in one process do not have isolated state. On one
        event loop they would deliver each other's events rather than fail, which is
        also why ``run_async`` refuses a second hosted node. Nautilus's guidance is
        one node per process; a runner therefore hosts one deployment instance, and
        more instances run as more runner processes. Refusing here names the
        instance that already holds the runner, before the contender's strategy is
        built or a node is built and has to be disposed again.

        The refusal is final for this command: retrying cannot free the node, so it
        must not spend the restart budget. The command coordinator normally refuses
        earlier, before the artifact is activated; this is the guard for a node that
        started in between.
        """
        holder = self.node_holder()
        if holder is not None:
            raise EngineDeploymentRefused(
                "runner_engine_occupied",
                f"deployment instance {holder.deployment_instance_id!r} already holds this "
                "runner's event loop; nautilus runs one live node per process, so stop it "
                f"or run another runner process before deploying {deployment_instance_id!r}",
            )

    def _judge_toolkit(
        self, artifact: ActivatedEngineArtifactV1, identity: _DeploymentIdentity
    ) -> ToolkitConsistency:
        """Compare the toolkit and engine the strategy was built against with this image's.

        On live the command runtime has already refused a mismatch before activating
        the artifact, which is the refusal that keeps strategy code from running.
        This second judgement, the same ``judge`` on the same identities, is the
        last check before a node is built, for any deployment that reaches the host
        another way; it refuses the same mismatch with the same reason, finally and
        without a restart. Testnet and sandbox deploy and warn here.
        """
        toolkit = judge(build_identity_of(artifact), self._runtime_toolkit_identity())
        if toolkit.consistent:
            return toolkit
        summary = toolkit.summary()
        if identity.trading_mode == "live":
            reason = toolkit.refusal_reason() or "runtime_toolkit_differs_from_build"
            raise EngineDeploymentRefused(
                reason,
                "live runs a strategy only on the toolkit and engine it was built against; "
                f"build toolkit {summary['build_toolkit_manifest'] or summary['build_toolkit_version']}"
                f" engine {summary['build_engine_version']}, runtime toolkit "
                f"{summary['runtime_candidate_version']} engine {summary['runtime_engine_version']}"
                f" ({toolkit.state.value}); republish the strategy for this runner image",
            )
        _log.warning(
            "runtime_toolkit_differs",
            deployment_instance_id=identity.instance_id,
            trading_mode=identity.trading_mode,
            **summary,
        )
        return toolkit

    async def _sign_toolkit_difference(self, deployment_instance_id: str) -> None:
        """Sign the one runtime log of this deployment that says the toolkit differs.

        Each deploy records the difference with a deployment attempt drawn for that
        deploy, and the log is signed until it commits: a failure keeps it pending
        and the next valuation asks again. The correlation id is derived from the
        stream and the attempt, and the event id from the correlation id and the
        content, so a retry of the same deployment is the same event and the outbox
        keeps one; a recovery deploy after a runner restart draws a new attempt and
        is a second log rather than a replay of the first.
        """
        pending = self._unsigned_toolkit_differences.get(deployment_instance_id)
        logs = self._runtime_log()
        context = self._runner_fact_contexts.get(deployment_instance_id)
        if pending is None or logs is None or context is None:
            return
        toolkit, attempt = pending
        authority = context[0].authority
        try:
            await logs.emit(
                authority,
                level="WARN",
                component="custos.runtime",
                message="runtime_toolkit_differs",
                structured_fields=toolkit.summary(),
                correlation_id=runner_fact_event_id(
                    authority.stream_key, "runtime_toolkit_differs", attempt
                ),
            )
        except Exception as exc:  # noqa: BLE001 - asked again on the next valuation
            _log.error(
                "runtime_toolkit_differs_fact_failed",
                deployment_instance_id=deployment_instance_id,
                error_type=type(exc).__name__,
            )
            return
        # Only this deployment's log: while the outbox was being written, the
        # instance may have been stopped and deployed again with a log of its own.
        if self._unsigned_toolkit_differences.get(deployment_instance_id) is pending:
            self._unsigned_toolkit_differences.pop(deployment_instance_id, None)

    async def deploy(
        self,
        spec: dict,
        credential: dict,
        artifact: ActivatedEngineArtifactV1,
    ) -> str:
        if spec.get("connector") == "papertrade":
            return await self._prepare_papertrade_opening(spec, credential, artifact)
        instance = str(spec.get("deployment_instance_id"))
        ledger_slot = self._okx_ledger_slots.get(instance)
        ledger_owner = None
        try:
            if spec.get("connector") in {"okx", "okx_perpetual"} and spec.get("trading_mode") in {
                "testnet",
                "live",
            }:
                self._ensure_nt_available()
                if self._state_store is None or self._ledger_credential_resolver is None:
                    raise RuntimeError(
                        "normal OKX deployment requires its Store and ledger resolver"
                    )
                authority = EngineLifecycleAuthority.from_spec(spec)
                resolved = await self.replace_okx_ledger_owner(
                    self._state_store, authority, self._ledger_credential_resolver
                )
                ledger_owner = resolved.owner
                candidate = self._okx_ledger_slots.get(instance)
                if candidate is None or candidate.current is not ledger_owner:
                    raise RuntimeError("normal OKX deployment lost its resolved source")
                ledger_slot = candidate
                desired = await self._state_store.load_durable_desired_command(
                    authority.deployment_instance_id
                )
                expected = desired.command.to_runtime_spec().model_dump(mode="python")
                if any(spec.get(key) != value for key, value in expected.items()):
                    raise RuntimeError("normal OKX runtime spec differs from signed Store context")
                await asyncio.to_thread(resolved.owner.assert_current)
                credential = resolved.credential
            if self._platform_process_fence is None:
                return await self._deploy(spec, credential, artifact, ledger_slot)
            async with self._platform_start_lock:
                if ledger_owner is not None:
                    await asyncio.to_thread(ledger_owner.assert_current)
                return await self._deploy(spec, credential, artifact, ledger_slot)
        except BaseException as exc:
            if ledger_owner is not None:
                ledger_owner.retire("failed")
            self._retire_captured_okx_ledger_slot(instance, ledger_slot, "failed")
            if ledger_owner is None or not isinstance(exc, Exception):
                raise
            safe_error = _safe_okx_deployment_error(exc, resolved.credential)
        raise safe_error from None

    async def _prepare_papertrade_opening(
        self, spec: dict, credential: dict, artifact: ActivatedEngineArtifactV1
    ) -> str:
        from custos_toolkit.contracts.engine_profile import ENGINE_PROFILE_ID

        fence = self._platform_process_fence
        if fence is None:
            raise EngineDependencyUnavailable(
                "Papertrade opening requires the registered platform fence"
            )
        if self._venue_proxy is not None:
            raise EngineDeploymentRefused(
                "papertrade_opening_proxy_unsupported",
                "Papertrade opening observation does not support a venue proxy",
            )
        authority = EngineLifecycleAuthority.from_spec(spec)
        mount = ENGINE_PROFILE_ID in PAPERTRADE_HOLD_PROFILES
        if mount and not self.supports_venue("papertrade", authority.trading_mode):
            raise EngineDependencyUnavailable(
                "held Papertrade startup requires the measured Native runtime and signed bridges"
            )
        async with self._platform_start_lock:
            instance = str(authority.deployment_instance_id)
            self._require_the_only_node(instance)
            try:
                opening = await fence.open_papertrade_preparation(authority)
                self._papertrade_opening = (instance, opening)
                try:
                    if mount:
                        return await self._deploy_held_papertrade(opening, credential, artifact)
                    opening.prepare(credential, artifact=artifact)
                    try:
                        witness = (await opening.observe()).flat
                    except (ValueError, OSError) as error:
                        raise EngineDependencyUnavailable(
                            "Papertrade opening venue evidence could not be verified"
                        ) from error
                    _log.info(
                        "papertrade_opening_observed",
                        deployment_instance_id=instance,
                        native_block=witness.native_block,
                        public_block=witness.public_block,
                        finalized_block=witness.finalized_block,
                    )
                finally:
                    if self._papertrade_opening == (instance, opening):
                        opening.request_stop()
                        try:
                            await opening.wait_for_stop()
                        finally:
                            self._close_papertrade_opening()
            except PapertradeTargetCredentialInvalid as error:
                raise EngineDeploymentRefused(
                    "papertrade_target_session_invalid",
                    "registered Papertrade target credential does not match",
                ) from error
            except PlatformFenceError as error:
                if error.reason_code in {
                    "platform_account_occupied",
                    "platform_handoff_account_unavailable",
                    "platform_registry_unavailable",
                    "platform_storage_unavailable",
                }:
                    raise EngineDependencyUnavailable(error.reason_code) from error
                raise EngineDeploymentRefused(
                    error.reason_code, "registered Papertrade opening ownership is unavailable"
                ) from error
            raise EngineDependencyUnavailable(
                "Papertrade requires signed opening observation support"
            )

    async def _deploy_held_papertrade(
        self,
        opening: PapertradeClosedOpening,
        credential: dict,
        artifact: ActivatedEngineArtifactV1,
    ) -> str:
        node, strategy, lease, context = opening.prepare(
            credential, artifact=artifact, retain_execution_hold=True
        )
        if (
            context.tenant_id != self._tenant_id
            or str(context.runner_id) != self._runner_id
            or self._capability_receipt.runner_id != context.runner_id
        ):
            raise EngineDeploymentRefused(
                "papertrade_runner_scope_mismatch",
                "the signed Papertrade account belongs to another runner scope",
            )
        spec, authority = context.spec, context.authority
        identity = _deployment_identity(spec, authority)
        shutdown_policy = _shutdown_policy_from_spec(spec)
        boundary = await self._build_runner_safety_boundary(spec)
        if (
            not isinstance(boundary, RunnerReservationBoundary)
            or boundary.platform_opening_gate is None
        ):
            raise EngineDependencyUnavailable("Papertrade requires its durable opening order gate")
        if not callable(getattr(strategy, "is_ready", None)):
            raise EngineDeploymentRefused(
                "papertrade_strategy_readiness_missing",
                "the Papertrade strategy must expose its warmup readiness",
            )
        instance = identity.instance_id
        self._claim_execution_account_partition(spec, identity)
        boundary.platform_opening_gate.bind_process_lease(lease)
        if opening.uses_native_send_confirmation:
            boundary.platform_opening_gate.bind_native_send_capture(opening.capture_native_send)
        cache, handle, portfolio = node.cache, node.handle(), node.portfolio
        boundary.bind_platform_risk_observation(
            functools.partial(opening.require_fresh_risk_observation, cache=cache),
            freeze=opening.freeze_risk_increase,
        )
        fact_context = self._build_runner_fact_context(
            spec, credential, identity, runtime_strategy=strategy
        )
        self._attach_runtime_bridges(
            instance,
            strategy,
            cache,
            fact_context,
            boundary,
            source_authority=authority,
            connector=identity.connector,
        )
        opening.mount(strategy)
        try:
            witness = (await opening.observe(keep_running=True)).flat
        except (ValueError, OSError) as error:
            raise EngineDependencyUnavailable(
                "Papertrade opening venue evidence could not be verified"
            ) from error

        task = opening.running_task
        self._retire_opening_observation(instance)
        self._runner_fact_contexts[instance] = fact_context
        self._runner_safety_boundaries[instance] = boundary
        self._platform_process_leases[instance] = lease
        self._papertrade_runtimes[instance] = opening
        self._lifecycle_authorities[instance] = authority
        self._settlement_currencies[instance] = identity.settlement_currency
        self._shutdown_policies[instance] = shutdown_policy
        self._active_nodes[instance] = _NodeRuntime(
            node, task, handle, cache, portfolio, (strategy,), True
        )
        task.add_done_callback(functools.partial(self._on_node_task_done, instance))
        self._papertrade_opening = None
        _log.info(
            "papertrade_held_strategy_started",
            deployment_instance_id=instance,
            native_block=witness.native_block,
        )
        return instance

    def _close_papertrade_opening(self) -> None:
        if self._papertrade_opening is not None:
            instance, opening = self._papertrade_opening
            opening.close()
            self._papertrade_opening = None
            self._execution_account_partitions.pop(instance, None)
            self._event_forwarding_failures.pop(instance, None)

    async def _recover_papertrade_stop_node(
        self, verified: VerifiedRunnerCommand
    ) -> _NodeRuntime | None:
        if self._state_store is None:
            return None
        async with self._platform_start_lock:
            snapshot = await asyncio.to_thread(
                self._state_store.papertrade_stop_recovery_snapshot, verified
            )
            if snapshot is None:
                return None
            context = snapshot.context
            authority, spec = context.authority, context.spec
            instance = str(authority.deployment_instance_id)
            fence, resolver = (
                self._platform_process_fence,
                self._papertrade_stop_credential_resolver,
            )
            receipt = self._capability_receipt
            if (
                fence is None
                or resolver is None
                or receipt is None
                or context.tenant_id != self._tenant_id
                or str(context.runner_id) != self._runner_id
                or context.runner_id != receipt.runner_id
                or not self.supports_venue("papertrade", authority.trading_mode)
            ):
                raise EngineDependencyUnavailable(
                    "Papertrade STOP requires original journal recovery"
                )
            if self.node_holder() is not None:
                raise EngineDependencyUnavailable("Papertrade STOP recovery awaits the Native slot")
            scope = verified.command.to_runtime_spec().credential_scope
            credential = await resolver.resolve(verified, scope)
            opening = await fence.open_papertrade_preparation(authority)
            self._papertrade_opening = instance, opening
            try:
                identity = _deployment_identity(spec, authority)
                policy = _shutdown_policy_from_spec(spec)
                try:
                    recorded = await self._state_store.load_recorded_runner_safety_policy(
                        authority.trading_mode
                    )
                except RunnerStateAuthorityError as error:
                    raise EngineDependencyUnavailable(
                        "Papertrade STOP recovery requires its durable policy identity"
                    ) from error
                breaker = FallbackBreaker(
                    FallbackBreakerConfig.from_verified_policy(recorded.policy)
                )
                breaker.restore(peak_equity=Decimal(0), frozen=True)
                gate = PlatformOpeningGate(self._state_store, authority)
                boundary = RunnerReservationBoundary(
                    store=PlatformReservationStore(
                        self._state_store, deployment_instance_id=authority.deployment_instance_id
                    ),
                    runtime_id=authority.deployment_instance_id,
                    policy_id=recorded.policy.policy_id,
                    fallback_breaker=breaker,
                    trading_mode=authority.trading_mode,
                    platform_opening_gate=gate,
                )
                self._claim_execution_account_partition(spec, identity)
                node, strategy, lease = opening.prepare_stop_recovery(verified, context, credential)
                gate.bind_process_lease(lease)
                cache = node.cache
                fact_context = self._build_runner_fact_context(spec, credential, identity)
                fact_bridge = self._attach_runtime_bridges(
                    instance,
                    strategy,
                    cache,
                    fact_context,
                    boundary,
                    source_authority=authority,
                    connector=identity.connector,
                )
                if fact_bridge is None:
                    raise EngineDependencyUnavailable(
                        "Papertrade STOP recovery requires its signed fill bridge"
                    )
                handle, portfolio = node.handle(), node.portfolio
                task = opening.start_stop_recovery(verified)
                runtime = _NodeRuntime(
                    node,
                    task,
                    handle,
                    cache,
                    portfolio,
                    (strategy,),
                    True,
                    recovered_opening_fact_bridge=fact_bridge,
                )
                self._runner_fact_contexts[instance] = fact_context
                self._runner_safety_boundaries[instance] = boundary
                self._platform_process_leases[instance] = lease
                self._papertrade_runtimes[instance] = opening
                self._settlement_currencies[instance] = identity.settlement_currency
                self._shutdown_policies[instance] = policy
                self._active_nodes[instance] = runtime
                task.add_done_callback(functools.partial(self._on_node_task_done, instance))
                self._papertrade_opening = None
                return runtime
            finally:
                if self._papertrade_opening == (instance, opening):
                    opening.request_stop()
                    try:
                        await opening.wait_for_stop()
                    finally:
                        self._close_papertrade_opening()

    async def _deploy(
        self,
        spec: dict,
        credential: dict,
        artifact: ActivatedEngineArtifactV1,
        ledger_slot: OkxLedgerOwnerSlot | None = None,
    ) -> str:
        self._ensure_nt_available()
        lifecycle_authority = EngineLifecycleAuthority.from_spec(spec)
        identity = _deployment_identity(spec, lifecycle_authority)
        spec_id = identity.spec_id
        deployment_instance_id = identity.instance_id
        shutdown_policy = _shutdown_policy_from_spec(spec)
        if deployment_instance_id in self._active_nodes:
            # Idempotency guard: re-deploying a live spec must go through stop first
            # (structural changes are stop + re-deploy), never silently replace it.
            raise RuntimeError(
                f"deployment instance {deployment_instance_id!r} already deployed; call stop first"
            )
        if deployment_instance_id in self._stopping:
            # The run may be over and dropped from the registry already. Its stop still has
            # the node, and would release what a new run of the instance registers.
            raise RuntimeError(
                f"deployment instance {deployment_instance_id!r} is still being stopped"
            )

        if not artifact.activation_id.strip():
            raise RuntimeError("verified artifact activation identity is required")
        # The runner and the message bus are both thread-local in 2.0, so two hosted
        # nodes on one event loop would cross-wire each other's events rather than
        # fail. Nautilus refuses the second run for that reason; this refuses it
        # first, where the message can say which deployment already holds the loop
        # and before anything of the contender is built. Running more than one
        # deployment per runner needs a thread or a process per node.
        self._require_the_only_node(deployment_instance_id)
        # Judged before the host builds anything; on live the command runtime refused
        # the same mismatch before the artifact was activated.
        toolkit = self._judge_toolkit(artifact, identity)
        create_strategy = getattr(artifact, "create_strategy", None)
        strategy = create_strategy() if callable(create_strategy) else artifact.strategy

        venue = _venue_module_for(identity.connector)
        require_authorized_trading_scope(strategy, spec, venue.build_instrument_id_strings)
        declare_run(
            strategy,
            instance_id=deployment_instance_id,
            trading_mode=identity.trading_mode,
            state_root=self._state_root,
            signed=self._runner_safety_boundary_factory is not None,
            kept_risk_state_before=self._state_store is not None
            and takes_a_position_over(spec, identity.trading_mode)
            and self._state_store.risk_state_was_kept_sync(UUID(deployment_instance_id)),
        )
        ask_admission = getattr(strategy, "declare_entry_admission", None)
        if callable(ask_admission):
            # So that it takes no stop down for an order the gate would refuse.
            ask_admission(functools.partial(self._entry_refusals, deployment_instance_id))
        # Refuse before anything reaches the venue: an account check that went out
        # directly would already be the connection the proxy was named to prevent.
        data_config_for_mode = self._venue_function(venue, "build_data_client_config_for_mode")
        trading_mode = identity.trading_mode
        exec_plan = None
        if self._platform_process_fence is not None:
            exec_plan = self._build_exec_plan(trading_mode, spec, credential, venue)
            try:
                self._platform_process_leases[
                    deployment_instance_id
                ] = await self._platform_process_fence.claim_closed(
                    lifecycle_authority, exec_plan[0]
                )
            except PlatformFenceError as error:
                if error.reason_code in {
                    "platform_account_occupied",
                    "platform_alias_lock_unavailable",
                    "platform_registry_unavailable",
                    "platform_storage_unavailable",
                }:
                    raise EngineDependencyUnavailable(error.reason_code) from error
                raise EngineDeploymentRefused(
                    error.reason_code, "registered platform account ownership is unavailable"
                ) from error
        try:
            await venue.validate_account_configuration(spec, credential)
            data_cfg = data_config_for_mode(spec, credential, trading_mode)
            exec_cfg, exec_factory, reconciliation = exec_plan or self._build_exec_plan(
                trading_mode, spec, credential, venue
            )
            runner_safety_boundary = await self._build_runner_safety_boundary(spec)
            lease = self._platform_process_leases.get(deployment_instance_id)
            if lease is not None and runner_safety_boundary is not None:
                opening_gate = runner_safety_boundary.platform_opening_gate
                if opening_gate is None:
                    raise RuntimeError("platform process ownership requires a signed opening gate")
                opening_gate.bind_process_lease(lease)
            nautilus_cfg = spec.get("nautilus_config") or {}
            self._claim_execution_account_partition(spec, identity)
            builder = LiveNode.builder(
                self._trader_id(deployment_instance_id),
                TraderId(self._trader_id(deployment_instance_id)),
                _environment_for_mode(trading_mode),
            )
            builder = builder.with_logging(_logger_config(spec))
            exec_engine = _exec_engine_config(trading_mode)
            if exec_engine is not None:
                # It replaces the whole execution engine config, so it goes before
                # the reconciliation flag and lookback that set fields of it.
                builder = builder.with_exec_engine_config(exec_engine)
            # Real venues reconcile against exchange account state; the sandbox has none.
            builder = builder.with_reconciliation(reconciliation)
            builder = _apply_nautilus_knobs(builder, nautilus_cfg)
            client_name = venue.client_name(spec)
            builder = builder.add_data_client(
                client_name,
                venue.data_client_factory(),
                data_cfg,
            )
            builder = _add_exec_client(
                builder,
                client_name,
                exec_factory,
                exec_cfg,
                trading_mode,
            )
            node = builder.build()
        except BaseException as exc:
            self._release_execution_account_partition(deployment_instance_id)
            if isinstance(exc, Exception):
                _log.error(
                    "nt_startup_failure",
                    deployment_instance_id=deployment_instance_id,
                    spec_id=spec_id,
                    **_sanitize_exception(
                        _safe_okx_deployment_error(exc, credential)
                        if ledger_slot is not None
                        else exc
                    ),
                )
            raise

        try:
            # Everything between taking the account partition and registering the node
            # is one ownership scope. This validation used to sit between two cleanup
            # blocks without being in either, so any of its exits kept the partition
            # and left the node undisposed -- and with the instance not yet in
            # _active_nodes, stop() could not undo it. The corrected config was then
            # refused by a deployment that had never started.
            fact_context = self._build_runner_fact_context(
                spec,
                credential,
                identity,
                runtime_strategy=strategy,
                okx_ledger_owner=ledger_slot.current if ledger_slot is not None else None,
            )
            opening_provider = (
                self._build_opening_inventory_provider(
                    spec,
                    lifecycle_authority,
                    node=node,
                    deployment=fact_context[0],
                    client_name=client_name,
                    exec_config=exec_cfg,
                    credential=credential,
                    ledger=fact_context[1],
                )
                if fact_context is not None
                else None
            )
            discipline = self._new_cancel_discipline(deployment_instance_id, venue)
            order_watch = self._new_order_watch(
                deployment_instance_id,
                cache=node.cache,
                discipline=discipline,
                boundary=runner_safety_boundary,
                ledger=fact_context[1] if fact_context is not None else None,
                strategy=strategy,
            )
            fact_bridge = self._attach_runtime_bridges(
                deployment_instance_id,
                strategy,
                node.cache,
                fact_context,
                runner_safety_boundary,
                client_order_id_len_limit=venue.client_order_id_len_limit(),
                client_order_id_validator=venue.client_order_id_is_valid,
                cancel_discipline=discipline,
                order_watch=order_watch,
                source_authority=lifecycle_authority,
                okx_ledger_slot=ledger_slot,
                connector=identity.connector,
            )
            confirm_reconciliation_at_start(
                strategy,
                instance_id=deployment_instance_id,
                connector=identity.connector,
                reconciliation=reconciliation,
            )
            # The last hook on ``on_start``, so that nothing of the strategy runs before it.
            self._leverage_findings.pop(deployment_instance_id, None)
            if needs_leverage_check(identity.connector, trading_mode):
                check = LeverageCheck(
                    venue.build_binance_futures_leverages(spec),
                    leverage_reader(spec, credential, self._venue_proxy),
                    functools.partial(self._report_leverage, deployment_instance_id),
                )
                check.install(strategy)
        except Exception:
            self._dispose_and_release_node(deployment_instance_id, node)
            raise
        try:
            self._retire_opening_observation(deployment_instance_id)
            if fact_context is not None:
                self._runner_fact_contexts[fact_context[0].deployment_instance_id] = fact_context
            if opening_provider is not None:
                self._opening_inventory_providers[deployment_instance_id] = opening_provider
            if runner_safety_boundary is not None:
                self._runner_safety_boundaries[deployment_instance_id] = runner_safety_boundary
                if self._state_store is not None:
                    reduce_only = await asyncio.to_thread(
                        self._state_store.load_reduce_only_sync,
                        lifecycle_authority.deployment_instance_id,
                    )
                    if reduce_only is not None:
                        runner_safety_boundary.enter_reduce_only(reduce_only.takeover_id)
                if getattr(runner_safety_boundary, "reduce_only", None) is not None:
                    self._tell_strategy_of_hold(runner_safety_boundary, strategy, False)
            self._cancel_disciplines[deployment_instance_id] = discipline
            self._dust_at_stop.pop(deployment_instance_id, None)
            self._stopped_unread.discard(deployment_instance_id)
            node.add_strategy(strategy)
            if self._state_store is not None and takes_a_position_over(spec, trading_mode):
                if await self._state_store.load_released_generation(
                    lifecycle_authority.deployment_instance_id
                ):
                    # Held here and not where the takeover is run, so that no other way of
                    # starting this deployment can skip it.
                    self._takeovers.add(deployment_instance_id)
                    if fact_bridge is not None:
                        books = await self._state_store.load_takeover_books(
                            lifecycle_authority.deployment_instance_id
                        )
                        fact_bridge.bind_recovered_position(books)
                # The engine names a position after the strategy, and gives the strategy its
                # full name only now. Kept before the run, so that a first fill missed while
                # the runner was down can still be booked under the position it made.
                self._state_store.remember_engine_strategy_sync(
                    lifecycle_authority.deployment_instance_id,
                    registered_native_strategy_id(strategy),
                )
            # Last synchronous step before the strategy can run. The pending
            # request may be newer than either the inherited or stored hold.
            pending = self._pending_reduce_only.get(deployment_instance_id)
            if pending is not None:
                if runner_safety_boundary is None:
                    raise EngineDependencyUnavailable(
                        "a pending reduce-only hold needs an order gate"
                    )
                runner_safety_boundary.enter_reduce_only(pending)
                self._tell_strategy_of_hold(runner_safety_boundary, strategy, False)
            # Captured before the run: run_async moves the node into the awaitable, and
            # reaching for these through the node afterwards raises.
            handle, cache, portfolio = node.handle(), node.cache, node.portfolio
            task = asyncio.create_task(
                self._run_node_for_opening(deployment_instance_id, node, ledger_slot)
            )
        except Exception:
            self._retire_opening_observation(deployment_instance_id)
            self._runner_fact_contexts.pop(deployment_instance_id, None)
            self._opening_inventory_providers.pop(deployment_instance_id, None)
            self._runner_safety_boundaries.pop(deployment_instance_id, None)
            self._takeovers.discard(deployment_instance_id)
            self._cancel_disciplines.pop(deployment_instance_id, None)
            self._event_forwarding_failures.pop(deployment_instance_id, None)
            self._dispose_and_release_node(deployment_instance_id, node)
            raise
        task.add_done_callback(
            lambda task, instance_id=deployment_instance_id: self._on_node_task_done(
                instance_id, task
            )
        )
        self._active_nodes[deployment_instance_id] = _NodeRuntime(
            node=node,
            task=task,
            handle=handle,
            cache=cache,
            portfolio=portfolio,
            strategies=(strategy,),
            reconciliation_enabled=reconciliation,
            opens_under_release=self._opens_under_release(
                spec, trading_mode, runner_safety_boundary
            ),
        )
        self._start_order_watch(deployment_instance_id, order_watch)
        self._pending_reduce_only.pop(deployment_instance_id, None)
        self._start_standing_reports(deployment_instance_id)
        self._lifecycle_authorities[deployment_instance_id] = lifecycle_authority
        # Derived from the pairs rather than the open positions: at this moment there are
        # no positions, and the startup guards read equity immediately.
        self._settlement_currencies[deployment_instance_id] = identity.settlement_currency
        self._shutdown_policies[deployment_instance_id] = shutdown_policy
        if not toolkit.consistent:
            self._unsigned_toolkit_differences[deployment_instance_id] = (toolkit, uuid4().hex)
            await self._sign_toolkit_difference(deployment_instance_id)

        _log.info(
            "nt_deploy_started",
            deployment_instance_id=deployment_instance_id,
            spec_id=spec_id,
            trading_mode=trading_mode,
            connector=identity.connector,
            venue=identity.venue,
            permission_scope=credential.get("permission_scope"),
            artifact_activation_id=artifact.activation_id,
            strategy=type(strategy).__name__,
            shutdown_position_policy=shutdown_policy.position_policy,
        )
        return deployment_instance_id

    def _build_exec_plan(self, trading_mode: str, spec: dict, credential: dict, venue):
        """Resolve (exec_config, exec_factory, reconciliation) for the trading mode.

        sandbox fills locally against real-time prices (no exchange contact); testnet
        and live place real orders on the venue's own endpoints. Real venues reconcile
        against exchange account state, the sandbox has none. What a mode costs is the
        venue module's to say -- a live plan on Binance requires control-plane-signed
        promotion evidence, and a venue with no live delivery refuses outright.
        """
        if trading_mode == "sandbox":
            starting_balances = (spec.get("sandbox") or {}).get(
                "starting_balances"
            ) or _DEFAULT_STARTING_BALANCES
            exec_cfg = venue.build_exec_client_config_sandbox(spec, credential, starting_balances)
            return exec_cfg, SandboxExecutionClientFactory(), False
        if trading_mode == "testnet":
            exec_cfg = self._venue_function(venue, "build_exec_client_config_testnet")(
                spec, credential
            )
            return exec_cfg, venue.exec_client_factory(), True
        if trading_mode == "live":
            _log.warning(
                "nt_live_deploy_requested",
                spec_id=spec.get("deployment_spec_id"),
                connector=spec.get("connector"),
                promotion_id=spec.get("promotion_id"),
            )
            exec_cfg = self._venue_function(venue, "build_exec_client_config_live")(
                spec, credential
            )
            return exec_cfg, venue.exec_client_factory(), True
        raise RuntimeError(
            f"unsupported trading_mode {trading_mode!r} (expected sandbox / testnet / live)"
        )

    def _venue_function(self, venue, name: str) -> Callable[..., Any]:
        """A venue module function that reaches the venue, routed through the proxy.

        A venue that cannot take the proxy refuses once one is named. Connecting
        directly would expose the egress address the operator configured the proxy
        to hide, and fail where the venue is unreachable without it.
        """
        function = getattr(venue, name)
        if getattr(venue, "SUPPORTS_VENUE_PROXY", False):
            return functools.partial(function, proxy=self._venue_proxy)
        if self._venue_proxy is not None:
            raise RuntimeError(
                f"venue module {venue.__name__.rsplit('.', 1)[-1]} does not route through a "
                f"proxy; refusing to connect directly while {self._venue_proxy} is configured"
            )
        return function

    async def _build_runner_safety_boundary(self, spec: dict):
        """Build the reservation boundary this deployment's orders answer to.

        It no longer wraps the execution client: 2.0 has no seat there for python,
        so the gate goes on the strategy instead (see ``runner_safety``). What is
        built here is the boundary; ``_attach_runtime_bridges`` puts it in front of
        the strategy once the node exists and its cache can be read.
        """
        if self._runner_safety_boundary_factory is None:
            return None
        boundary = self._runner_safety_boundary_factory(spec)
        if isawaitable(boundary):
            boundary = await boundary
        if boundary is None:
            raise RuntimeError("runner safety boundary factory returned no boundary")
        return boundary

    def _attach_runtime_bridges(
        self,
        deployment_instance_id: str,
        strategy,
        cache,
        fact_context,
        runner_safety_boundary=None,
        *,
        client_order_id_len_limit: int | None = None,
        client_order_id_validator=None,
        cancel_discipline: CancelDiscipline | None = None,
        order_watch: OrderWatch | None = None,
        source_authority: EngineLifecycleAuthority | None = None,
        okx_ledger_slot: OkxLedgerOwnerSlot | None = None,
        connector: str | None = None,
    ) -> RunnerFactEventBridge | None:
        """Wire the runner onto the strategy, or refuse the deploy.

        2.0 delivers order and position events nowhere else -- the internal message
        bus these bridges used to subscribe to has no python surface. Installing the
        forwarding is the host's job rather than the strategy's: the strategy arrives
        from a signed artifact and nothing constrains its ancestry, so a bridge that
        lived in a base class would quietly not exist for an artifact that did not
        inherit it.

        Safety first, then facts, matching the order the bus subscriptions were
        registered in.
        """
        signed_composition = (
            fact_context is not None
            or self._runner_fact_emitter is not None
            or self._capability_receipt is not None
            or self._runner_safety_boundary_factory is not None
        )
        if signed_composition and (
            fact_context is None
            or not isinstance(runner_safety_boundary, RunnerReservationBoundary)
            or runner_safety_boundary.platform_opening_gate is None
            or runner_safety_boundary.platform_opening_gate.authority != source_authority
        ):
            raise RuntimeError(
                "signed execution requires its signed fact stream and durable platform opening gate"
            )
        forwarding_failure = self._forwarding_failure_callback(
            deployment_instance_id, okx_ledger_slot
        )
        forwarder = StrategyEventForwarder(
            deployment_instance_id=deployment_instance_id,
            on_sink_failure=forwarding_failure,
        )
        fact_bridge: RunnerFactEventBridge | None = None
        if runner_safety_boundary is not None:
            runner_safety_boundary.bootstrap(forwarder)
        if fact_context is not None and self._runner_fact_emitter is not None:
            if self._capability_receipt is None:
                raise RuntimeError("RunnerFact bridge lacks its capability receipt")
            fact_bridge = RunnerFactEventBridge(
                emitter=self._runner_fact_emitter,
                deployment=fact_context[0],
                quantity_to_base=lambda instrument, quantity: _base_fill_quantity(
                    cache, instrument, quantity
                ),
                # The gate's own verdict, not a second judgement: the fact says what
                # the order was allowed to be.
                order_reduces_exposure=(
                    runner_safety_boundary.judged_risk_reducing
                    if runner_safety_boundary is not None
                    else None
                ),
                order_is_closed=lambda order_id: _order_is_closed(cache, order_id),
                runtime_log_emitter=RunnerRuntimeLogEmitter(
                    emitter=self._runner_fact_emitter,
                    capability=self._capability_receipt,
                    redactor=RuntimeLogRedactor(),
                ),
            )
            fact_bridge.bootstrap(forwarder)
        if cancel_discipline is not None:
            # Never raises: the discipline reports its own failures, so a broken
            # classifier does not mark the deployment's observations unreliable.
            forwarder.add_order_sink("cancel_discipline", cancel_discipline.on_order_event)
        if order_watch is not None:
            forwarder.add_order_sink("order_watch", order_watch.on_order_event)
        if self._source_inbox_path is not None and source_authority is not None:
            forwarder.add_order_sink(
                "external_source_lineage",
                functools.partial(
                    self._record_external_source_order_event,
                    deployment_instance_id,
                    source_authority,
                ),
            )
        if self._observation_sinks is not None:
            order_sink, position_sink = self._observation_sinks
            forwarder.add_order_sink(
                "observation", functools.partial(order_sink, deployment_instance_id)
            )
            forwarder.add_position_sink(
                "observation", functools.partial(position_sink, deployment_instance_id)
            )
        forwarder.install(strategy)
        if runner_safety_boundary is not None:
            self._install_order_gate(
                strategy,
                cache,
                runner_safety_boundary,
                fact_bridge,
                client_order_id_len_limit,
                client_order_id_validator,
                deployment_instance_id=deployment_instance_id,
                forwarding_failure=forwarding_failure,
                connector=connector,
            )
        return fact_bridge

    def _record_external_source_order_event(
        self, deployment_instance_id: str, authority: EngineLifecycleAuthority, event: Any
    ) -> None:
        """A source mapping failure suspends source intake, not signed host protection."""
        kind = type(event).__name__
        if kind == "OrderInitialized":
            tags = getattr(event, "tags", None)
            if not tags or not any(str(tag).startswith("target_delivery_id:") for tag in tags):
                return
        elif kind != "OrderFilled":
            return
        if deployment_instance_id in self._source_lineage_faults:
            return
        try:
            from custos.engines.nautilus.external_target_inbox import ExternalTargetInbox
            from custos.engines.nautilus.external_target_order_recorder import (
                ExternalTargetOrderRecorder,
            )

            if self._source_order_inbox is None:
                self._source_order_inbox = ExternalTargetInbox(self._source_inbox_path)
            ExternalTargetOrderRecorder(self._source_order_inbox, authority).on_order_event(event)
        except Exception as exc:  # noqa: BLE001 — source fault cannot stop signed host
            self._source_lineage_faults.add(deployment_instance_id)
            _log.error(
                "external_source_order_lineage_fault",
                deployment_instance_id=deployment_instance_id,
                error_type=type(exc).__name__,
            )

    def _install_order_gate(
        self,
        strategy,
        cache,
        boundary,
        fact_bridge,
        client_order_id_len_limit: int | None,
        client_order_id_validator=None,
        *,
        deployment_instance_id: str,
        forwarding_failure: Callable[[str, str], None],
        connector: str | None,
    ) -> None:
        """Put the reservation gate in front of the strategy's outbound orders.

        The gate acts on the account model the deployment's connector settles in, so a
        connector with no recorded model is refused here rather than guessed at.

        A refusal produces no nautilus event -- the order is never submitted, and 2.0
        only publishes an order's initialized event inside submit -- so the refusal is
        routed to the signed fact stream here. Without a fact bridge there is nowhere
        for it to go, and the deploy is refused rather than run with a gate that
        contains silently.
        """
        from custos.engines.nautilus.runner_safety import install_recorded_order_gate
        from custos.engines.nautilus.venues import order_gate_account_binding

        if fact_bridge is None:
            raise RuntimeError(
                "runner safety gate requires the signed fact stream: a refusal it does "
                "not record is exposure contained without evidence"
            )
        if connector is None:
            raise RuntimeError("runner safety gate requires the deployment's connector")
        account_model, account_venue = order_gate_account_binding(connector)
        install_recorded_order_gate(
            strategy,
            cache=cache,
            boundary=boundary,
            recorder=fact_bridge,
            on_recording_failure=functools.partial(forwarding_failure, "execution_records"),
            startup_check=functools.partial(self._require_taken_over, deployment_instance_id),
            client_order_id_len_limit=client_order_id_len_limit,
            client_order_id_validator=client_order_id_validator,
            account_model=account_model,
            venue=account_venue,
        )

    def _forwarding_failure_callback(
        self, instance: str, slot: OkxLedgerOwnerSlot | None
    ) -> Callable[[str, str], None]:
        owner = slot.current if slot is not None else None

        def record(sink: str, reason: str) -> None:
            if slot is not None:
                slot.retire_from_callback(owner, "failed")
            if self._okx_ledger_slots.get(instance) is slot:
                self._record_forwarding_failure(instance, sink, reason)

        return record

    def _record_forwarding_failure(
        self,
        deployment_instance_id: str,
        sink: str,
        reason: str,
    ) -> None:
        """Remember that an event never reached one of the runner's sinks.

        A sink that failed left a fact unrecorded or a reservation held, so what this
        deployment reports about itself is no longer trustworthy. get_engine_status
        says so from here on, which is what makes the failure reach anyone at all --
        the rust dispatch discarded the exception.
        """
        self._event_forwarding_failures.setdefault(deployment_instance_id, reason)
        _log.error(
            "nt_event_forwarding_degraded",
            deployment_instance_id=deployment_instance_id,
            sink=sink,
            reason=reason,
        )

    def _build_runner_fact_context(
        self,
        spec: dict,
        credential: dict,
        identity: _DeploymentIdentity,
        *,
        runtime_strategy: object | None = None,
        okx_ledger_owner: OkxLedgerObservationOwner | None = None,
    ):
        if self._runner_fact_emitter is None or self._capability_receipt is None:
            return None
        strategy_id = spec.get("strategy_id")
        if not strategy_id:
            raise RuntimeError("validated DeploymentSpec lost its canonical strategy_id")
        deployment_spec_digest = str(spec.get("deployment_spec_digest") or "").strip()
        if not deployment_spec_digest:
            raise RuntimeError(
                "validated DeploymentSpec lacks explicit DeploymentInstance/spec digest authority"
            )
        required_projectors = ["settlement", "risk", "health"]
        if identity.trading_mode in {"testnet", "live"}:
            required_projectors.append("reconciliation")
        self._capability_receipt.require_scope_bindings(
            projectors=required_projectors,
            trading_mode=identity.trading_mode,
            deployment_instance_id=identity.instance_id,
            deployment_spec_id=identity.spec_id,
            deployment_spec_digest=deployment_spec_digest,
            strategy_id=strategy_id,
        )
        authority = RunnerFactAuthority(
            tenant_id=self._tenant_id or "",
            trading_mode=identity.trading_mode,
            runner_id=self._capability_receipt.runner_id,
            deployment_instance_id=UUID(identity.instance_id),
            deployment_spec_id=UUID(identity.spec_id),
            deployment_spec_digest=deployment_spec_digest,
            generation=int(spec["generation"]),
            strategy_id=UUID(str(strategy_id)),
            capability_version_id=self._capability_receipt.capability_version_id,
            capability_version=self._capability_receipt.capability_version,
            capability_manifest_digest=self._capability_receipt.manifest_digest,
        )
        currency = identity.settlement_currency
        if currency not in SUPPORTED_CURRENCIES:
            raise RuntimeError(f"settlement currency {currency!r} is outside RunnerFact v1")
        provider = None
        if identity.trading_mode in {"testnet", "live"} and identity.connector != "papertrade":
            factory = self._venue_function(
                _venue_module_for(identity.connector), "venue_ledger_source"
            )
            if identity.connector in {"okx", "okx_perpetual"}:
                if not isinstance(okx_ledger_owner, OkxLedgerObservationOwner):
                    raise RuntimeError("normal OKX provider requires its resolved owner")
                provider = factory(spec, credential, ledger_owner=okx_ledger_owner)
            else:
                provider = factory(spec, credential)
            follow = getattr(provider, "follow_wallet", None)
            if callable(follow) and self._state_store is not None:
                follow(
                    functools.partial(
                        self._state_store.load_wallet_trail_sync, UUID(identity.instance_id)
                    )
                )
        strategy_version, timeframe = strategy_signal_metadata(
            spec,
            runtime_strategy=runtime_strategy,
        )
        coverage_started_at = None
        if spec.get("reconciliation_coverage_started_at") is not None:
            try:
                parsed_coverage_start = datetime.fromisoformat(
                    str(spec["reconciliation_coverage_started_at"]).replace("Z", "+00:00")
                )
                if (
                    parsed_coverage_start.tzinfo is None
                    or parsed_coverage_start.utcoffset() is None
                ):
                    raise ValueError("timestamp has no UTC offset")
                coverage_started_at = parsed_coverage_start.astimezone(UTC)
            except ValueError as exc:
                raise RuntimeError(
                    "reconciliation coverage start is not an ISO-8601 timestamp"
                ) from exc
        deployment = RunnerFactDeployment(
            authority=authority,
            deployment_instance_id=identity.instance_id,
            deployment_spec_id=identity.spec_id,
            deployment_spec_digest=deployment_spec_digest,
            venue=identity.venue,
            connector=identity.connector,
            currency=currency,
            reconciliation_available=provider is not None,
            wallet_account_missing=(
                identity.connector == "binance_perpetual"
                and getattr(provider, "wallet_account", False) is None
            ),
            strategy_version=strategy_version,
            timeframe=timeframe,
            reconciliation_coverage_started_at=coverage_started_at,
            valuation_checkpoint_available=(
                self._capability_receipt.capability_manifest.get("runner_fact_contracts", {})
                .get("reconciliation", {})
                .get("valuation_checkpoint")
                == "v1"
            ),
        )
        return deployment, provider

    def _build_opening_inventory_provider(
        self,
        spec: dict,
        authority: EngineLifecycleAuthority,
        *,
        node,
        deployment: RunnerFactDeployment,
        client_name: str,
        exec_config,
        credential: Mapping[str, Any] | None = None,
        ledger: object | None = None,
    ):
        connector = str(spec["connector"])
        if authority.trading_mode == "sandbox":
            try:
                # Native owner access must be acquired before run_async consumes node.
                handle = node.account_capture_handle(ClientId(client_name))
            except AttributeError:
                return InventoryUnavailable(authority, connector, "native_capture_api_unavailable")
            except Exception:
                return InventoryUnavailable(
                    authority, connector, "native_capture_handle_unavailable"
                )
            try:
                scope = NativeInventoryScope(
                    deployment.authority,
                    connector,
                    deployment.currency,
                    client_name,
                    str(exec_config.account_id),
                    str(exec_config.venue),
                )
                collector = NativeOpeningInventoryCollector(
                    scope,
                    handle,
                    self._capability_receipt.capability_manifest,
                    self._native_runtime_artifact_identity,
                )
                if collector.source.account_type != str(exec_config.account_type):
                    raise ValueError("native account type differs from the actual execution config")
                return collector
            except Exception:
                return InventoryUnavailable(authority, connector, "native_capture_source_invalid")
        if connector == "binance_perpetual":
            return self._binance_opening_inventory_provider(
                spec, authority, deployment, credential or {}, ledger
            )
        if connector not in {"sodex", "sodex_perpetual"}:
            return InventoryUnavailable(authority, connector, "connector_inventory_unsupported")
        try:
            scope = InventoryAccountScope.from_spec(
                spec, tenant_id=self._tenant_id, runner_id=UUID(self._runner_id)
            )
        except (TypeError, ValueError, KeyError):
            return InventoryUnavailable(authority, connector, "opening_account_scope_unavailable")
        return SodexOpeningInventoryCollector(scope)

    def _binance_opening_inventory_provider(
        self,
        spec: Mapping[str, Any],
        authority: EngineLifecycleAuthority,
        deployment: RunnerFactDeployment,
        credential: Mapping[str, Any],
        ledger: object | None,
    ) -> BinanceOpeningInventoryCollector | InventoryUnavailable:
        connector = deployment.connector
        digest = declared_runtime_image_digest(self._capability_receipt.capability_manifest)
        uid = (
            self._venue_account_uids.known(authority.trading_mode, credential)
            if self._venue_account_uids is not None
            else None
        )
        try:
            # The start check compared the two; this observation states what was read.
            verified = uid is not None and uid == specified_account_uid(spec)
        except BinanceAccountUidError:
            verified = False
        if digest is None:
            reason = "runtime_image_undeclared"
        elif not verified:
            reason = "opening_account_uid_unread"
        elif not isinstance(ledger, BinanceVenueLedgerSource):
            reason = "opening_account_source_unavailable"
        else:
            return BinanceOpeningInventoryCollector(
                BinanceInventoryScope(deployment.authority, connector, uid, digest), ledger
            )
        _log.warning(
            "binance_opening_inventory_unavailable",
            deployment_instance_id=deployment.deployment_instance_id,
            reason_code=reason,
        )
        return InventoryUnavailable(authority, connector, reason)

    def requires_start_equity(self, runtime_spec: Mapping[str, Any]) -> bool:
        return (
            self._runner_fact_emitter is not None
            and runtime_spec.get("connector") == "binance_perpetual"
            and runtime_spec.get("trading_mode") in {"testnet", "live"}
        )

    async def observe_start_equity(self, authority: EngineLifecycleAuthority) -> StartEquity:
        """The ready engine's first equity, for the transaction that records its start."""

        instance = str(authority.deployment_instance_id)
        context = self._runner_fact_contexts.get(instance)
        if context is None or self._lifecycle_authorities.get(instance) != authority:
            raise RuntimeError("the started instance has no signed fact scope")
        deployment = context[0]
        bundle = await self.runner_fact_opening_bundle(instance, deployment.currency)
        plan = opening_fact_plan(deployment.authority, deployment.connector, bundle)
        if not plan.primary:
            raise RuntimeError("the started instance has no observable equity")
        return StartEquity(deployment.authority, plan)

    def runner_fact_opening_repeat_wanted(self, deployment_instance_id: str) -> bool:
        """The last opening capture found the account changing and may be taken again soon."""

        provider = self._opening_inventory_providers.get(deployment_instance_id)
        return isinstance(provider, BinanceOpeningInventoryCollector) and provider.repeat_wanted

    def runner_fact_opening_release_ready(self, deployment_instance_id: str) -> bool:
        """Whether this venue's observations may answer a release command yet."""

        provider = self._opening_inventory_providers.get(deployment_instance_id)
        return not isinstance(provider, BinanceOpeningInventoryCollector) or provider.release_ready

    async def read_opening_account_inventory(
        self, authority: EngineLifecycleAuthority
    ) -> (
        OpeningAccountInventory
        | NativeOpeningAccountInventory
        | BinanceOpeningAccountInventory
        | InventoryUnavailable
    ):
        """Read independent public account observations without opening or signing anything."""
        instance = str(authority.deployment_instance_id)
        provider = self._opening_inventory_providers.get(instance)
        connector = (
            provider.scope.connector
            if isinstance(
                provider,
                (
                    SodexOpeningInventoryCollector,
                    NativeOpeningInventoryCollector,
                    BinanceOpeningInventoryCollector,
                ),
            )
            else "unknown"
        )

        def unavailable(reason):
            return InventoryUnavailable(authority, connector, reason)

        runtime = self._active_nodes.get(instance)
        observation_epoch = self._opening_observation_epochs.get(instance, 0)
        boundary = self._runner_safety_boundaries.get(instance)
        if (
            runtime is None
            or runtime.task.done()
            or instance in self._stopping
            or self._lifecycle_authorities.get(instance) != authority
            or boundary is None
            or boundary.platform_opening_gate is None
            or boundary.platform_opening_gate.authority != authority
        ):
            return unavailable("opening_instance_not_current")
        gate = boundary.platform_opening_gate
        try:
            before = await gate.current_running_desired()
            if (
                before.command.tenant_id != self._tenant_id
                or str(before.command.runner_id) != self._runner_id
            ):
                return unavailable("opening_source_identity_mismatch")
            if isinstance(provider, InventoryUnavailable):
                return provider
            if isinstance(provider, NativeOpeningInventoryCollector):
                context = self._runner_fact_contexts.get(instance)
                if (
                    context is None
                    or provider.scope.authority != context[0].authority
                    or provider.scope.connector != before.command.to_runtime_spec().connector
                    or provider.scope.currency != context[0].currency
                    or before.command.trading_mode != "sandbox"
                ):
                    raise RunnerFactObservationRetired("native opening account scope changed")
                expected_scope = provider.scope
            elif isinstance(provider, BinanceOpeningInventoryCollector):
                context = self._runner_fact_contexts.get(instance)
                runtime_spec = before.command.to_runtime_spec().model_dump(mode="python")
                if (
                    context is None
                    or provider.scope.authority != context[0].authority
                    or provider.scope.connector != runtime_spec["connector"]
                    or provider.scope.account_uid != specified_account_uid(runtime_spec)
                ):
                    raise RunnerFactObservationRetired("Binance opening account scope changed")
                expected_scope = provider.scope
            elif isinstance(provider, SodexOpeningInventoryCollector):
                expected_scope = InventoryAccountScope.from_spec(
                    before.command.to_runtime_spec().model_dump(mode="python"),
                    tenant_id=before.command.tenant_id,
                    runner_id=before.command.runner_id,
                )
                if provider.scope != expected_scope:
                    raise RunnerFactObservationRetired("opening account scope changed")
            else:
                return unavailable("opening_inventory_provider_missing")
            # Venue latency must never hold the desired-state SQLite writer lock.
            result = await provider.collect()
            try:
                after = await gate.current_running_desired()
            except Exception as exc:
                raise RunnerFactObservationRetired(
                    "opening desired state became unavailable during capture"
                ) from exc
            if (
                before.command_fingerprint != after.command_fingerprint
                or self._active_nodes.get(instance) is not runtime
                or runtime.task.done()
                or instance in self._stopping
                or self._lifecycle_authorities.get(instance) != authority
                or self._opening_inventory_providers.get(instance) is not provider
                or self._opening_observation_epochs.get(instance, 0) != observation_epoch
            ):
                raise RunnerFactObservationRetired("opening observation retired during capture")
            if isinstance(result, InventoryUnavailable):
                return result
            if result.scope != expected_scope:
                raise RunnerFactObservationRetired("opening observation scope changed")
            return result
        except (RunnerFactObservationRetired, ObservationClockUnreliable):
            raise
        except Exception:
            # A typed unavailable observation retains uncertainty; it grants no
            # order permission and cannot manufacture a zero account.
            return unavailable("opening_observation_unavailable")

    def _declared_currency(self, deployment_instance_id: str) -> str | None:
        """The currency this instance settles in, or None with a record of why not.

        deploy registers it beside the node and stop drops both, so an active instance
        without one means those two fell out of step. Returning None degrades to the
        pre-fix behaviour -- equity goes unreliable on any multi-currency account and the
        guards fail closed -- which is safe but must never happen quietly.
        """
        currency = self._settlement_currencies.get(deployment_instance_id)
        if currency is None:
            _log.warning(
                "settlement_currency_unregistered",
                deployment_instance_id=deployment_instance_id,
            )
        return currency

    async def stop(self, deployment_instance_id: str) -> None:
        boundary = await self.stop_at_boundary(deployment_instance_id)
        if boundary.reap is not None:
            # Callers of a plain stop need the node gone before they continue, as
            # they always have; only the signed stop command acts before the reap. One that
            # is cancelled stops waiting, and the reap goes on without it.
            await asyncio.shield(boundary.reap)

    async def stop_at_signed_boundary(self, verified) -> EngineStopBoundary:
        return await self.stop_at_boundary(
            str(verified.command.deployment_instance_id), verified_stop=verified
        )

    async def stop_at_boundary(
        self, deployment_instance_id: str, *, verified_stop=None
    ) -> EngineStopBoundary:
        """Stop the node and report how the stop ended, valuing it at the boundary.

        The shutdown policy runs first, while the strategy still receives events.
        The node is then asked to stop; once its run task has ended, and before the
        kernel is disposed, the account is read once. Nothing can trade after the
        run has ended, and disposal empties the captured portfolio, so that read is
        the only one that values the stop itself.

        A run that ignores the graceful stop is cancelled. A run that outlasts the
        cancellation as well may still be running: it is left registered and
        undisposed, reaped in the background, and reported with ``reaped=False``.
        A second stop while that reap is pending reports the same reap and does
        not run the shutdown policy again.

        One stop runs per instance at a time. A second caller waits on the first
        stop and gets its answer, success or failure, and a caller that is
        cancelled stops waiting without stopping the stop. A failure is not
        remembered past the waiters it reached: the next stop starts afresh.
        """
        self._retire_okx_ledger_slot(deployment_instance_id, "stopped")
        in_flight = self._stops_in_flight.get(deployment_instance_id)
        if in_flight is None:
            if deployment_instance_id in self._active_nodes:
                self._retire_opening_observation(deployment_instance_id)
            stop = (
                self._stop_at_boundary_once(deployment_instance_id)
                if verified_stop is None
                else self._stop_at_boundary_once(
                    deployment_instance_id, verified_stop=verified_stop
                )
            )
            in_flight = asyncio.ensure_future(stop)
            self._stops_in_flight[deployment_instance_id] = in_flight
            in_flight.add_done_callback(
                functools.partial(self._forget_stop_in_flight, deployment_instance_id)
            )
        return await asyncio.shield(in_flight)

    def _forget_stop_in_flight(
        self, deployment_instance_id: str, task: asyncio.Task[EngineStopBoundary]
    ) -> None:
        if self._stops_in_flight.get(deployment_instance_id) is task:
            self._stops_in_flight.pop(deployment_instance_id, None)
        # Every waiter may have been cancelled; the outcome is still observed here.
        if not task.cancelled() and task.exception() is not None:
            _log.warning(
                "nt_stop_failed",
                deployment_instance_id=deployment_instance_id,
                **_sanitize_exception(task.exception()),
            )

    async def _stop_at_boundary_once(
        self, deployment_instance_id: str, *, verified_stop=None
    ) -> EngineStopBoundary:
        requested_at = datetime.now(UTC)
        if (
            self._papertrade_opening is not None
            and self._papertrade_opening[0] == deployment_instance_id
        ):
            pending_opening = self._papertrade_opening
            pending_opening[1].request_stop()
            async with self._platform_start_lock:
                if self._papertrade_opening is pending_opening:
                    try:
                        await pending_opening[1].wait_for_stop()
                    finally:
                        self._close_papertrade_opening()
        pending = self._pending_reaps.get(deployment_instance_id)
        if pending is not None:
            return EngineStopBoundary(
                stop_requested_at=requested_at,
                node_was_running=True,
                stopped_gracefully=False,
                run_task_failed=False,
                reaped=False,
                stop_effective_at=None,
                reap=pending,
            )
        runtime = self._active_nodes.get(deployment_instance_id)
        if (
            runtime is not None
            and runtime.task.done()
            and deployment_instance_id not in self._papertrade_runtimes
        ):
            # The run was over before this stop. Its done-callback has not come to it yet,
            # or could not dispose of it.
            self._release_ended_node(deployment_instance_id, runtime)
            runtime = None
        if runtime is None:
            if deployment_instance_id in self._platform_process_leases:
                raise RuntimeError("platform account ownership remains held after startup cleanup")
            if verified_stop is not None:
                runtime = await self._recover_papertrade_stop_node(verified_stop)
        if runtime is None:
            # No node and no reap: nothing is being stopped, whatever an earlier stop left.
            self._stopping.discard(deployment_instance_id)
            unprotected = self.preserve_unprotected(deployment_instance_id)
            unfinished = self.flatten_unfinished(deployment_instance_id) or unprotected
            if unprotected:
                # Nothing runs that could place the stops it waited for.
                _log.error(
                    "nt_stop_preserve_still_unprotected",
                    deployment_instance_id=deployment_instance_id,
                )
            elif unfinished:
                # Nothing runs that could close it, so this stop is no better than the one
                # that was cut short.
                _log.error(
                    "nt_stop_flatten_still_unfinished",
                    deployment_instance_id=deployment_instance_id,
                )
            else:
                # Idempotent: stopping an unknown / already-stopped spec is a no-op.
                _log.info(
                    "nt_stop_noop_unknown_instance",
                    deployment_instance_id=deployment_instance_id,
                )
            return EngineStopBoundary(
                stop_requested_at=requested_at,
                node_was_running=False,
                stopped_gracefully=not unfinished,
                run_task_failed=False,
                reaped=True,
                stop_effective_at=requested_at,
            )

        # From here the node is this stop's, until it is released or given back. A run that
        # ends meanwhile is left to it by the done-callback, for the account is read after
        # the run and before the node is disposed of. So this comes before anything is
        # awaited, and so does reading what the end of the run would drop.
        self._stopping.add(deployment_instance_id)
        policy = self._shutdown_policies.get(
            deployment_instance_id,
            _ShutdownPolicy(position_policy="preserve", confirmation_timeout_secs=30.0),
        )
        currency = self._settlement_currencies.get(deployment_instance_id)
        held_papertrade = self._papertrade_runtimes.get(deployment_instance_id)
        # The platform's Papertrade has evidence of its own for what its account holds.
        up = held_papertrade is not None or runtime.has_run
        try:
            # A toolkit difference still unsigned is signed once more now, while the
            # node and its fact context still exist; the node's end drops the context.
            await self._sign_toolkit_difference_within_stop(deployment_instance_id)
            self._dust_at_stop.pop(deployment_instance_id, None)
            # Before the node is asked to stop, while the strategy is still Running
            # and therefore still receiving the events these bridges depend on.
            if held_papertrade is None:
                up = runtime.has_run
                if up:
                    await self._apply_shutdown_policy(deployment_instance_id, runtime, policy)
                else:
                    self._pass_over_shutdown_policy(deployment_instance_id, runtime, policy)
            elif held_papertrade.execution_released:
                if verified_stop is None:
                    held_papertrade.require_flat_stop(cache=runtime.cache)
                else:
                    boundary = self._runner_safety_boundaries.get(deployment_instance_id)
                    await held_papertrade.drain_signed_stop(
                        verified_stop,
                        cache=runtime.cache,
                        timeout_secs=policy.confirmation_timeout_secs,
                        flatten=policy.position_policy == "flatten",
                        record_order_event=boundary.on_order_event
                        if boundary is not None
                        else None,
                        fact_bridge=runtime.recovered_opening_fact_bridge,
                    )
        except BaseException:
            if held_papertrade is None:
                self._give_node_back(deployment_instance_id, runtime)
            else:
                # An exit that was not proved lets go of no Papertrade account: the node
                # stays with its lease, its run over or not, for the next stop to drain.
                self._stopping.discard(deployment_instance_id)
            raise
        try:
            return await self._end_run_at_boundary(
                deployment_instance_id, runtime, requested_at, currency, held_papertrade, up
            )
        except BaseException:
            # Not where the node was released, or left to a reap, on the way here.
            if (
                deployment_instance_id in self._stopping
                and deployment_instance_id not in self._pending_reaps
            ):
                if runtime.task.done():
                    self._give_node_back(deployment_instance_id, runtime)
                else:
                    self._reap_later(deployment_instance_id, runtime)
            raise

    def _give_node_back(self, deployment_instance_id: str, runtime: _NodeRuntime) -> None:
        """A stop that failed is done with the node. While its run goes on, the node stays
        for a later stop. A run that ended meanwhile is released here, once: its
        done-callback left that to the stop, and does not come again."""
        self._stopping.discard(deployment_instance_id)
        if not runtime.task.done():
            return
        try:
            self._release_stopped_node(deployment_instance_id, runtime)
        except Exception as error:  # noqa: BLE001 - the stop's own failure outranks this
            # The account is held until the node is disposed of; the next stop tries again.
            _log.error(
                "nt_platform_process_reap_failed",
                deployment_instance_id=deployment_instance_id,
                error_type=type(error).__name__,
            )

    async def _end_run_at_boundary(
        self,
        deployment_instance_id: str,
        runtime: _NodeRuntime,
        requested_at: datetime,
        currency: str | None,
        held_papertrade: PapertradeClosedOpening | None,
        up: bool,
    ) -> EngineStopBoundary:
        """The shutdown policy is carried out: end the run, value it and release the node.

        A run that was never ``up`` is ended and released all the same. Its account was not
        read from the venue, so it is not valued, and it counts as no engine running."""
        task = runtime.task
        stopped_gracefully = True
        run_task_failed = False
        try:
            # The handle is how a hosted run is stopped: run_async owns the node, so
            # calling stop on the node itself would be refused. Awaiting the task is
            # what waits for the shutdown sequence to finish.
            if held_papertrade is not None:
                held_papertrade.request_stop()
            elif not task.done():
                runtime.handle.stop()
            await asyncio.wait_for(asyncio.shield(task), timeout=self._stop_timeout_secs)
        except asyncio.CancelledError:
            if task.done():
                # The run itself was cancelled by someone else: it has ended, but
                # not by the stop it was asked for.
                run_task_failed = True
            else:
                await self._reap_after_caller_cancelled(deployment_instance_id, runtime)
                raise
        except TimeoutError:
            stopped_gracefully = False
            _log.error(
                "nt_stop_timeout",
                deployment_instance_id=deployment_instance_id,
                timeout_secs=self._stop_timeout_secs,
            )
        except Exception as exc:  # noqa: BLE001 — a node that died on its own is still stopped
            run_task_failed = True
            _log.warning(
                "nt_stop_run_task_error",
                deployment_instance_id=deployment_instance_id,
                **_sanitize_exception(exc),
            )
        valuation = None
        valuation_failure = None
        if not up:
            self._dust_at_stop[deployment_instance_id] = None
            self._stopped_unread.add(deployment_instance_id)
        elif stopped_gracefully and not run_task_failed and task.done():
            valuation, valuation_failure = self._value_stop_boundary(
                deployment_instance_id, runtime, currency
            )
        if not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=self._reap_timeout_secs)
            except TimeoutError:
                # The run outlived its cancellation too, so the node may still be
                # running. Nothing is disposed or forgotten and no stop is claimed;
                # the reap continues in the background and finishes the cleanup.
                _log.error(
                    "nt_stop_reap_timeout",
                    deployment_instance_id=deployment_instance_id,
                    timeout_secs=self._reap_timeout_secs,
                )
                reap = self._reap_later(deployment_instance_id, runtime)
                return EngineStopBoundary(
                    stop_requested_at=requested_at,
                    node_was_running=up,
                    stopped_gracefully=False,
                    run_task_failed=run_task_failed,
                    reaped=False,
                    stop_effective_at=None,
                    reap=reap,
                )
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 — reaping the run task
                if not task.done():
                    raise
        if deployment_instance_id not in self._dust_at_stop:
            # No boundary read to take it from: judge the positions alone, which is
            # not a valuation and needs none of what the stop failed to reach.
            self._dust_at_stop[deployment_instance_id] = self._position_dust_rows(
                deployment_instance_id, runtime
            )
        # Asked once before the node was stopped already; its release drops the log.
        await self._sign_toolkit_difference_within_stop(deployment_instance_id)
        self._release_stopped_node(deployment_instance_id, runtime)
        _log.info("nt_stop_completed", deployment_instance_id=deployment_instance_id)
        return EngineStopBoundary(
            stop_requested_at=requested_at,
            node_was_running=up,
            # A run that never was up closed nothing an earlier one had left open.
            stopped_gracefully=(
                stopped_gracefully and (up or not self.flatten_unfinished(deployment_instance_id))
            ),
            run_task_failed=run_task_failed,
            reaped=True,
            # Placed after the boundary read: the node was already stopped when the
            # account was read, so the stop is in effect no later than this.
            stop_effective_at=datetime.now(UTC),
            valuation=valuation,
            valuation_failure=valuation_failure,
        )

    async def _reap_after_caller_cancelled(
        self, deployment_instance_id: str, runtime: _NodeRuntime
    ) -> None:
        """Whoever awaited the stop was cancelled, not the run: still end the run. One that
        outlasts this too is left to the caller, as one that is not released."""
        runtime.task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(runtime.task), timeout=self._reap_timeout_secs)
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 — reaping the run task
            pass
        if runtime.task.done():
            await self._sign_toolkit_difference_within_stop(deployment_instance_id)
            self._release_stopped_node(deployment_instance_id, runtime)

    def _value_stop_boundary(
        self,
        deployment_instance_id: str,
        runtime: _NodeRuntime,
        currency: str | None,
    ) -> tuple[StopBoundaryValuation | None, str | None]:
        """Read the account of a node whose run has ended, before it is disposed."""
        observed_at = datetime.now(UTC)
        snapshot = self._portfolio_snapshot_provider.snapshot(
            runtime, currency=currency, refuse_float=True
        )
        # The last look at the account before the node goes: what the stop leaves.
        self._dust_at_stop[deployment_instance_id] = [holding.row() for holding in snapshot.dust]
        if (
            not snapshot.signable
            or currency is None
            or snapshot.currency != currency
            or not snapshot.price_watermarks_complete
        ):
            _log.warning(
                "nt_stop_boundary_valuation_unreliable",
                deployment_instance_id=deployment_instance_id,
                reason=snapshot.unreliable_reason
                or ("portfolio_dust_unpriced" if snapshot.unpriced_dust else None)
                or ("price_watermark_missing" if snapshot.reliable else None),
            )
            return None, "valuation_unreliable"
        marks_oldest_at = None
        if snapshot.marks_oldest_ns is not None:
            # Truncated to microseconds, so the watermark is never later than the price.
            seconds, nanos = divmod(snapshot.marks_oldest_ns, 1_000_000_000)
            marks_oldest_at = datetime.fromtimestamp(seconds, UTC).replace(
                microsecond=nanos // 1000
            )
        return (
            StopBoundaryValuation(
                currency=currency,
                equity=snapshot.equity,
                open_positions=tuple(snapshot.runner_fact_rows()),
                observed_at=observed_at,
                marks_oldest_at=marks_oldest_at,
            ),
            None,
        )

    def _reap_later(
        self, deployment_instance_id: str, runtime: _NodeRuntime
    ) -> asyncio.Future[datetime]:
        """Leave a run that outlived its cancellation, and its node, to the background. Every
        stop until it is over reports this reap."""
        reap = asyncio.ensure_future(self._reap_in_background(deployment_instance_id, runtime))
        self._pending_reaps[deployment_instance_id] = reap
        return reap

    async def _reap_in_background(self, deployment_instance_id: str, runtime: _NodeRuntime):
        """Wait for a run that outlived its cancellation, then release it. A reap that is
        cancelled itself gives the node back: the run's done-callback then releases it."""
        try:
            try:
                # However it ends: this neither cancels the run nor raises what it raised.
                await asyncio.wait({runtime.task})
                reaped_at = datetime.now(UTC)
                await self._sign_toolkit_difference_within_stop(deployment_instance_id)
            except BaseException:
                self._give_node_back(deployment_instance_id, runtime)
                raise
            self._release_stopped_node(deployment_instance_id, runtime)
            _log.info("nt_stop_reaped", deployment_instance_id=deployment_instance_id)
            return reaped_at
        finally:
            self._pending_reaps.pop(deployment_instance_id, None)

    async def _sign_toolkit_difference_within_stop(self, deployment_instance_id: str) -> None:
        """Sign once more, but give up after ``_stop_sign_timeout_secs``.

        Giving up is a failed attempt: the log stays pending, and the node's release
        records it as lost. The stop goes on either way.
        """
        try:
            await asyncio.wait_for(
                self._sign_toolkit_difference(deployment_instance_id),
                timeout=self._stop_sign_timeout_secs,
            )
        except TimeoutError:
            _log.error(
                "runtime_toolkit_differs_fact_failed",
                deployment_instance_id=deployment_instance_id,
                error_type="TimeoutError",
            )

    def _drop_unsigned_toolkit_difference(self, deployment_instance_id: str) -> None:
        """Forget what is pending for a node that is released, and say that it is lost.

        If it is still unsigned here (every attempt failed, or the context ended with the
        node) a local ERROR records what the log would have said and under which attempt:
        the loss is not silent.
        """
        pending = self._unsigned_toolkit_differences.pop(deployment_instance_id, None)
        if pending is None:
            return
        toolkit, attempt = pending
        _log.error(
            "runtime_toolkit_differs_unsigned_at_stop",
            deployment_instance_id=deployment_instance_id,
            attempt=attempt,
            **toolkit.summary(),
        )

    def _release_stopped_node(self, deployment_instance_id: str, runtime: _NodeRuntime) -> None:
        # Only once the run has ended: run_async holds the node until then, and
        # 2.0 disposal releases the kernel without touching the runner's loop.
        self._retire_opening_observation(deployment_instance_id)
        self._dispose_and_release_node(deployment_instance_id, runtime.node)
        self._peak_equity.pop(deployment_instance_id, None)
        self._settlement_currencies.pop(deployment_instance_id, None)
        self._runner_fact_contexts.pop(deployment_instance_id, None)
        self._opening_inventory_providers.pop(deployment_instance_id, None)
        read_entry = self._opening_fact_reads.get(deployment_instance_id)
        if read_entry is not None and read_entry[1].done():
            self._opening_fact_reads.pop(deployment_instance_id, None)
        self._runner_safety_boundaries.pop(deployment_instance_id, None)
        self._takeovers.discard(deployment_instance_id)
        self._cancel_disciplines.pop(deployment_instance_id, None)
        self._signed_unpriced_dust.pop(deployment_instance_id, None)
        self._drop_unsigned_toolkit_difference(deployment_instance_id)
        self._event_forwarding_failures.pop(deployment_instance_id, None)
        if self._active_nodes.get(deployment_instance_id) is runtime:
            self._active_nodes.pop(deployment_instance_id, None)
        self._containment_confirmed.discard(deployment_instance_id)
        self._lifecycle_authorities.pop(deployment_instance_id, None)
        self._shutdown_policies.pop(deployment_instance_id, None)
        self._stopping.discard(deployment_instance_id)

    def _release_ended_node(self, deployment_instance_id: str, runtime: _NodeRuntime) -> None:
        """Release a node whose run ended with no stop under way. Nobody stops a node that is
        gone, so it is disposed of here: until then its strategy holds on to what the
        instance's next run needs, the lock of its checkpoint directory."""
        if deployment_instance_id not in self._platform_process_leases:
            self._dispose_node(deployment_instance_id, runtime.node)
            self._forget_ended_node(deployment_instance_id)
            return
        try:
            self._release_stopped_node(deployment_instance_id, runtime)
        except Exception as error:  # noqa: BLE001 - a failed reap retains ownership
            _log.error(
                "nt_platform_process_reap_failed",
                deployment_instance_id=deployment_instance_id,
                error_type=type(error).__name__,
            )

    def _forget_ended_node(self, deployment_instance_id: str) -> None:
        """Drop what a run that is over was registered for, its account included."""
        self._retire_opening_observation(deployment_instance_id)
        self._active_nodes.pop(deployment_instance_id, None)
        self._containment_confirmed.discard(deployment_instance_id)
        self._runner_fact_contexts.pop(deployment_instance_id, None)
        self._opening_inventory_providers.pop(deployment_instance_id, None)
        read_entry = self._opening_fact_reads.get(deployment_instance_id)
        if read_entry is not None and read_entry[1].done():
            self._opening_fact_reads.pop(deployment_instance_id, None)
        self._runner_safety_boundaries.pop(deployment_instance_id, None)
        self._takeovers.discard(deployment_instance_id)
        self._event_forwarding_failures.pop(deployment_instance_id, None)
        self._release_execution_account_partition(deployment_instance_id)
        self._shutdown_policies.pop(deployment_instance_id, None)

    def _dispose_and_release_node(self, deployment_instance_id: str, node: object) -> None:
        opening = self._papertrade_runtimes.get(deployment_instance_id)
        if opening is not None:
            opening.close()
            self._papertrade_runtimes.pop(deployment_instance_id)
            self._platform_process_leases.pop(deployment_instance_id)
            self._release_execution_account_partition(deployment_instance_id)
            return
        disposed = self._dispose_node(deployment_instance_id, node)
        if not disposed and deployment_instance_id in self._platform_process_leases:
            raise RuntimeError("platform account ownership is held until node disposal succeeds")
        self._release_execution_account_partition(deployment_instance_id)

    def _dispose_node(self, deployment_instance_id: str, node: object) -> bool:
        """Release the node's kernel once its run has ended.

        The 1.x version of this took care to avoid ``TradingNode.dispose()``, which
        assumed the node owned its event loop and would cancel every task on it. 2.0
        disposal closes external ingress, disposes the kernel and marks the handle
        stopped -- it does not reach into the host's loop -- so the care is no longer
        warranted and the plain call is the whole of it.

        The platform lease remains held if disposal cannot prove cleanup.
        """
        try:
            node.dispose()
        except Exception as exc:  # noqa: BLE001 — the run has already ended; report and continue
            _log.error(
                "nt_node_disposal_failed",
                deployment_instance_id=deployment_instance_id,
                **_sanitize_exception(exc),
            )
            return False
        return True

    @staticmethod
    def _prepare_shutdown(strategies: tuple, position_policy: str) -> None:
        for strategy in strategies:
            prepare = getattr(strategy, "prepare_shutdown", None)
            if callable(prepare):
                prepare(position_policy)
            else:
                pause = getattr(strategy, "pause", None)
                if callable(pause):
                    pause()

    def _pass_over_shutdown_policy(
        self, deployment_instance_id: str, runtime: _NodeRuntime, policy: _ShutdownPolicy
    ) -> None:
        """Carry no policy out for a run that never came up. Its cache holds nothing because
        nothing was read, so it can neither show that a position is closed nor that no entry
        rests, and its strategy was not started and could send nothing. What is at the venue
        stays as it is. Should the strategy be stopped all the same, it withdraws no
        protection."""
        self._prepare_shutdown(runtime.strategies, "preserve")
        _log.warning(
            "nt_shutdown_policy_not_carried_out",
            deployment_instance_id=deployment_instance_id,
            position_policy=policy.position_policy,
            reason="the run never came up",
        )

    async def _apply_shutdown_policy(
        self,
        deployment_instance_id: str,
        runtime: _NodeRuntime,
        policy: _ShutdownPolicy,
    ) -> None:
        strategies = runtime.strategies
        reason_code = (
            self._close_out_of_reach(deployment_instance_id, runtime)
            if policy.position_policy == "flatten"
            else None
        )
        if reason_code is not None:
            # What is remembered of an earlier flatten stays: this run could place no stop.
            _log.warning(
                "nt_shutdown_flatten_left_as_preserve",
                deployment_instance_id=deployment_instance_id,
                reason_code=reason_code,
            )
            self._prepare_shutdown(strategies, "preserve")
            await self._preserve_and_confirm_shutdown(
                deployment_instance_id,
                runtime,
                strategies,
                timeout_secs=policy.confirmation_timeout_secs,
            )
            return
        self._prepare_shutdown(strategies, policy.position_policy)
        if policy.position_policy == "flatten":
            try:
                await self._flatten_and_confirm_shutdown(
                    deployment_instance_id,
                    runtime,
                    strategies,
                    timeout_secs=policy.confirmation_timeout_secs,
                )
            except BaseException as error:
                if not runtime.task.done():
                    # Timed out, failed or cancelled: the node runs on, and the position may
                    # still be there with its stops already withdrawn.
                    self._give_up_flatten(deployment_instance_id, strategies)
                    raise
                if self._holds_nothing(deployment_instance_id, runtime):
                    # It was all closed before the run ended, also where the stop had run out
                    # of time, failed or was cancelled before it looked again. Nothing is
                    # held that an earlier preserve could have left without a stop.
                    self._unfinished_flattens.discard(deployment_instance_id)
                    self._uncovered_preserves.discard(deployment_instance_id)
                    self._log_flatten_confirmed(deployment_instance_id)
                    if isinstance(error, Exception):
                        return
                    raise
                # Nothing runs that could send a stop, so the strategies are not asked for one.
                self._unfinished_flattens.add(deployment_instance_id)
                _log.error(
                    "nt_shutdown_flatten_cut_short",
                    deployment_instance_id=deployment_instance_id,
                    error_type=type(error).__name__,
                    position_may_be_open_and_unprotected=True,
                )
                if isinstance(error, EngineFlattenUnfinished) or not isinstance(error, Exception):
                    raise
                raise EngineFlattenUnfinished from error
        else:
            await self._preserve_and_confirm_shutdown(
                deployment_instance_id,
                runtime,
                strategies,
                timeout_secs=policy.confirmation_timeout_secs,
            )
        # This run was up, and so had taken over whatever an earlier one left.
        self._unfinished_flattens.discard(deployment_instance_id)
        # The stop was confirmed, flat or kept: what a preserve before it left is settled.
        self._uncovered_preserves.discard(deployment_instance_id)

    def takeover_in_progress(self, deployment_instance_id: str) -> bool:
        """Whether this node has yet to be shown to hold what the runner recorded."""
        return deployment_instance_id in self._takeovers

    def _require_taken_over(self, deployment_instance_id: str) -> None:
        # A stop keeps the position and withdraws what could still add to it. It may do that
        # before the takeover is over; what it may place is decided by the opening gate.
        if (
            deployment_instance_id in self._takeovers
            and deployment_instance_id not in self._stopping
        ):
            raise RunnerOpeningGateClosed("custos_runner_takeover_in_progress")

    def engine_positions(self, deployment_instance_id: str) -> tuple[tuple[str, str, Decimal], ...]:
        """What the engine holds open: position id, instrument id, signed quantity."""
        cache = self._active_nodes[deployment_instance_id].cache
        rows = []
        for position in cache.positions_open():
            quantity = Decimal(str(position.quantity))
            rows.append(
                (
                    str(position.id),
                    str(position.instrument_id),
                    quantity if bool(position.is_long) else quantity.copy_negate(),
                )
            )
        return tuple(rows)

    def enter_reduce_only(self, deployment_instance_id: str, identity: UUID) -> None:
        """Close the gate now or carry the request to the next node of this instance."""
        boundary = self._runner_safety_boundaries.get(deployment_instance_id)
        if boundary is None or deployment_instance_id not in self._active_nodes:
            self._pending_reduce_only[deployment_instance_id] = identity
            return
        boundary.enter_reduce_only(identity)
        self._tell_strategies_of_hold(deployment_instance_id, boundary)

    def leave_reduce_only(self, deployment_instance_id: str, identity: UUID) -> None:
        """Let this deployment add exposure again, as its store already says."""
        if self._pending_reduce_only.get(deployment_instance_id) == identity:
            del self._pending_reduce_only[deployment_instance_id]
        boundary = self._runner_safety_boundaries.get(deployment_instance_id)
        if boundary is not None:
            boundary.leave_reduce_only(identity)
            if deployment_instance_id in self._active_nodes:
                self._tell_strategies_of_hold(deployment_instance_id, boundary)

    def _tell_strategies_of_hold(self, deployment_instance_id: str, boundary: Any) -> None:
        for strategy in self._active_nodes[deployment_instance_id].strategies:
            self._tell_strategy_of_hold(boundary, strategy, boundary.new_exposure_held)

    @staticmethod
    def _tell_strategy_of_hold(boundary: object | None, strategy: object, held: bool) -> None:
        # The gate is what refuses. The strategy is told as well, so that it takes no stop
        # down for an order the gate would refuse; one built on an earlier toolkit has no
        # ear for it. It hears of one hold, whichever reason the gate has.
        tell = getattr(strategy, "hold_new_exposure", None)
        if callable(tell):
            tell(held or getattr(boundary, "reduce_only", None) is not None)

    def new_exposure_refusals(self, deployment_instance_id: str) -> tuple[str, ...]:
        """Everything the runner knows of that keeps this run from adding exposure now."""
        boundary = self._runner_safety_boundaries.get(deployment_instance_id)
        pending = deployment_instance_id in self._pending_reduce_only
        if boundary is None:
            return ("not_running", "reduce_only") if pending else ("not_running",)
        refusals = boundary.new_exposure_refusals()
        if pending and "reduce_only" not in refusals:
            refusals = (*refusals, "reduce_only")
        if self.takeover_in_progress(deployment_instance_id):
            refusals = ("takeover_in_progress", *refusals)
        # The strategy's own, not the gate's: it asks for no entry while this stands.
        if self.drawdown_stop(deployment_instance_id) is not None:
            refusals = (*refusals, "drawdown_reached")
        return refusals

    def _entry_refusals(self, deployment_instance_id: str) -> tuple[str, ...]:
        """What the strategy hears when it asks whether it may add exposure; empty: it may.

        A run without an order gate has nothing here that would refuse it."""
        if deployment_instance_id not in self._runner_safety_boundaries:
            return ()
        return self.new_exposure_refusals(deployment_instance_id)

    def drawdown_stop(self, deployment_instance_id: str) -> dict[str, str] | None:
        """Why the strategy opens nothing since when, if its maximum drawdown stopped it."""
        runtime = self._active_nodes.get(deployment_instance_id)
        for strategy in () if runtime is None else runtime.strategies:
            stop = getattr(strategy, "drawdown_stop", None)
            if stop is not None:
                return {
                    "stopped_at": render_utc_nanos(int(stop.at_ns)),
                    # The other reasons are sentences about a file; its log has them.
                    "reason": "max_drawdown"
                    if stop.reason == "max_drawdown"
                    else "risk_state_unusable",
                    "peak_equity": str(Decimal(stop.peak_equity)),
                    "equity": str(Decimal(stop.equity)),
                }
        return None

    def reset_drawdown_peak(
        self, deployment_instance_id: str, *, operator: str, reason: str
    ) -> dict[str, Any]:
        """Have the strategy take what the account is worth now for its peak.

        On the event loop, where the strategy's own callbacks run. Raises ``ControlRefused``
        with the strategy's reason, and nothing is changed then."""
        for strategy in self._active_nodes[deployment_instance_id].strategies:
            if getattr(strategy, "drawdown_stop", None) is None:
                continue
            try:
                done = strategy.reset_drawdown_peak(operator=operator, reason=reason)
            except Exception as exc:
                code = getattr(exc, "code", None)
                if type(code) is not str or not code.isidentifier():
                    raise
                raise ControlRefused(f"strategy_{code}", str(exc)) from exc
            return {
                "peak_before": str(Decimal(done.peak_before)),
                "equity": str(Decimal(done.equity)),
                "waits_for_next_day": done.waits_for_next_day is True,
            }
        raise ControlRefused("not_stopped", "no drawdown stop is in force")

    def _remember_kept_risk_state(
        self, authority: EngineLifecycleAuthority, runtime: _NodeRuntime
    ) -> None:
        """A started strategy has written its risk state, if it keeps one."""
        kept = any(getattr(row, "risk_state_kept", False) is True for row in runtime.strategies)
        if not kept or self._state_store is None:
            return
        try:
            self._state_store.remember_kept_risk_state_sync(authority.deployment_instance_id)
        except Exception as exc:  # noqa: BLE001 - the next start is only told less
            _log.error(
                "nt_kept_risk_state_not_recorded",
                deployment_instance_id=str(authority.deployment_instance_id),
                error_type=type(exc).__name__,
            )

    def withdraw_added_exposure(self, deployment_instance_id: str, reason: str) -> int | None:
        """Ask for every working order that could add to the position to be cancelled.

        Returns how many there were, or None where the orders could not be read.
        """
        runtime = self._active_nodes.get(deployment_instance_id)
        if runtime is None:
            return None
        return self._cancel_risk_increasing_orders(deployment_instance_id, runtime, reason)

    def finish_takeover(self, deployment_instance_id: str) -> None:
        """Let the node's orders reach the order gate."""
        self._takeovers.discard(deployment_instance_id)

    def _close_out_of_reach(self, deployment_instance_id: str, runtime: _NodeRuntime) -> str | None:
        """Why the gate will never let a close out for a position this run holds; None where
        there is no such reason.

        The gate is released to a run that was ready. A stop that fails until then, as that of
        a run whose start failed, would fail for good: the instance could be neither stopped
        nor started again. A run that was ready and never released, and whose signed command
        a newer one replaced, will never be released either. Either run is stopped with the
        position and its stops left."""
        boundary = self._close_gate(deployment_instance_id)
        if boundary is None:
            return None
        try:
            positions, _orders = self._open_venue_state(runtime)
        except RuntimeError:
            return None
        if not self._without_dust(deployment_instance_id, runtime, positions):
            return None
        if self.takeover_in_progress(deployment_instance_id):
            return "takeover_in_progress"
        reason_code = boundary.close_refusal()
        if not runtime.seen.ready:
            return reason_code
        return reason_code if reason_code == "opening_gate_superseded" else None

    @staticmethod
    def _log_flatten_confirmed(deployment_instance_id: str) -> None:
        _log.info("nt_shutdown_flatten_confirmed", deployment_instance_id=deployment_instance_id)

    def _holds_nothing(self, deployment_instance_id: str, runtime: _NodeRuntime) -> bool:
        """Whether the cache has no position and no order that may still trade. One that
        cannot be read does not show that."""
        try:
            positions, orders = self._open_venue_state(runtime)
        except RuntimeError:
            return False
        return not orders and not self._without_dust(deployment_instance_id, runtime, positions)

    def flatten_unfinished(self, deployment_instance_id: str) -> bool:
        """Whether a run of this instance ended before the flatten its stop had declared was
        confirmed, and no later run of it has been ready, or up and stopped, since.

        Its position may be open at the venue with its stops withdrawn, and nothing here can
        reach it: only a new run guards or closes it. Known for as long as this process
        lives.
        """
        return deployment_instance_id in self._unfinished_flattens

    def preserve_unprotected(self, deployment_instance_id: str) -> bool:
        """Whether a run of this instance ended while its stop, which keeps the positions,
        waited for them to be covered by stops resting at the venue, and no later run of it
        has been ready since.

        What it holds may be open at the venue without a stop, and nothing here can place
        one: only a new run does. Known for as long as this process lives.

        That includes a run that ended after such a stop had failed, by whatever path: the
        stop gave up while the run went on, the venue could not be read, or the stop was
        cancelled, and the run then ended -- between two deliveries as well -- before a
        stop of it was confirmed, or a flatten of it found nothing held.
        """
        if deployment_instance_id in self._unprotected_preserves:
            return True
        if deployment_instance_id not in self._uncovered_preserves:
            return False
        runtime = self._active_nodes.get(deployment_instance_id)
        return runtime is None or runtime.task.done()

    @staticmethod
    def _give_up_flatten(deployment_instance_id: str, strategies: tuple) -> None:
        """Tell the strategies that the flatten they were told of is over and unfinished, so
        that they protect again what is still held. Never raises: whoever asked for the stop
        has to hear why it ended.

        The node may end later without another word, and a strategy stopped as one that is
        flattened cancels every order it has. So one that was told of the flatten and has no
        way to hear that it is over is told to preserve its positions instead."""
        for strategy in strategies:
            incomplete = getattr(strategy, "shutdown_incomplete", None)
            if not callable(incomplete):
                prepare = getattr(strategy, "prepare_shutdown", None)
                if not callable(prepare):
                    continue
                incomplete = functools.partial(prepare, "preserve")
            try:
                incomplete()
            except Exception as exc:  # noqa: BLE001 - the stop's own failure outranks this
                _log.error(
                    "nt_shutdown_flatten_give_up_failed",
                    deployment_instance_id=deployment_instance_id,
                    strategy=type(strategy).__name__,
                    error_type=type(exc).__name__,
                )
            else:
                _log.warning(
                    "nt_shutdown_flatten_given_up",
                    deployment_instance_id=deployment_instance_id,
                    strategy=type(strategy).__name__,
                )

    @staticmethod
    def _open_venue_state(runtime: _NodeRuntime) -> tuple[list, list]:
        """The open positions, and every order that may still trade, each once and in the
        cache's order: every order the cache holds that is not closed. That is those that
        rest at the venue, those it has not answered yet, those the emulator holds, and those
        just built and not sent yet, as the order a native close leaves behind."""
        cache = runtime.cache
        try:
            positions = list(cache.positions_open())
            at_work = {
                str(order.client_order_id): order
                for group in (cache.orders_open, cache.orders_inflight, cache.orders_emulated)
                for order in group()
            }
            orders = {
                str(order.client_order_id): order
                for order in cache.orders()
                if str(order.client_order_id) in at_work or not bool(order.is_closed)
            }
            for client_order_id, order in at_work.items():
                orders.setdefault(client_order_id, order)
        except Exception as exc:  # noqa: BLE001 - an unreadable venue cache is not confirmation
            raise RuntimeError("shutdown venue state could not be confirmed") from exc
        return positions, list(orders.values())

    def _resting_and_adding(
        self, deployment_instance_id: str, runtime: _NodeRuntime, orders: list
    ) -> tuple[list, list]:
        """Those of ``orders`` that are at rest, and those not answered yet that could add
        exposure.

        For whoever closes the position. Its close is on its way until it is answered, beside
        the protection still there: judged together, one of the two would be one too many, and
        the close would be withdrawn. So the ones on their way are judged by themselves, and
        one that only reduces is in neither list: it is waited for. An order built and not
        sent yet is on its way as well."""
        at_rest = {
            str(order.client_order_id)
            for group in (runtime.cache.orders_open, runtime.cache.orders_emulated)
            for order in group()
        }
        unanswered = [order for order in orders if str(order.client_order_id) not in at_rest]
        unanswered_ids = {str(order.client_order_id) for order in unanswered}
        resting = [order for order in orders if str(order.client_order_id) not in unanswered_ids]
        return resting, self._risk_increasing_orders(deployment_instance_id, runtime, unanswered)

    def _risk_increasing_orders(
        self,
        deployment_instance_id: str,
        runtime: _NodeRuntime,
        orders: list,
        unprotected: frozenset[str] = frozenset(),
    ) -> list:
        """The working orders that could add exposure, by the order gate's capacity rule.

        By what each order would do to the one open position on its instrument, not by its
        reduce-only flag: a spot venue refuses that flag, so its exits carry none. A plain
        order is kept only where what is left of it to fill fits in what the orders kept
        before it leave of the position; anything that cannot be proven so is counted as
        risk-increasing and withdrawn. The order of judgement is: what this node's gate
        claims for closes the cache does not hold, then reduce-only orders, which the venue
        keeps reducing and which are the protection to keep, then the plain stops that
        protect the position, then every other plain order; within each group the cache's
        order. So a plain stop claims the position before a take-profit does.

        On an instrument in ``unprotected``, every plain closing order that is not a stop is
        withdrawn as well, to leave room for the stop the strategy has yet to place.
        """
        from custos.core.order_reservation_boundary import ReductionClaims
        from custos.engines.nautilus.runner_safety import NautilusCachedOrderSemantics

        semantics = NautilusCachedOrderSemantics(runtime.cache)
        boundary = self._runner_safety_boundaries.get(deployment_instance_id)
        # Without a boundary nothing registered an amendment: one in flight is unprovable.
        claims_of = getattr(boundary, "reduction_claims", None)
        if not callable(claims_of):
            claims_of = None

        def rank(order: Any) -> int:
            try:
                if bool(order.is_reduce_only):
                    return 0
                return 1 if semantics.order_is_protective_stop(order) else 2
            except Exception:  # noqa: BLE001 - judged last; its own judgement says the rest
                return 2

        kept: dict[str, set[str]] = {}
        risk_increasing = []
        ranked = sorted(enumerate(orders), key=lambda item: (rank(item[1]), item[0]))
        for _index, order in ranked:
            try:
                instrument_id = semantics.order_instrument_id(order)
                ahead = kept.setdefault(instrument_id, set())
                if bool(order.is_reduce_only):
                    ahead.add(str(order.client_order_id))
                    continue
                room_for_a_stop = instrument_id in unprotected and (
                    not semantics.order_is_protective_stop(order)
                )
                claims = claims_of(instrument_id) if claims_of is not None else ReductionClaims()
                if not room_for_a_stop and semantics.resting_order_is_kept(
                    order, claims, ahead=frozenset(ahead)
                ):
                    ahead.add(str(order.client_order_id))
                    continue
            except Exception as exc:  # noqa: BLE001 - unjudged counts as risk-increasing
                _log.error(
                    "nt_order_risk_unjudged",
                    deployment_instance_id=deployment_instance_id,
                    client_order_id=str(getattr(order, "client_order_id", None)),
                    error_type=type(exc).__name__,
                )
            risk_increasing.append(order)
        return risk_increasing

    @staticmethod
    def _instrument_ids(positions: list, orders: list) -> set:
        return {
            instrument_id
            for item in (*positions, *orders)
            if (instrument_id := getattr(item, "instrument_id", None)) is not None
        }

    async def _preserve_and_confirm_shutdown(
        self,
        deployment_instance_id: str,
        runtime: _NodeRuntime,
        strategies: tuple,
        *,
        timeout_secs: float,
    ) -> None:
        """Preserve positions/protection while removing risk-increasing orders.

        Where a strategy declares that it rests stops at the venue, the stop is confirmed
        only once everything held is covered by them as well: each poll first asks the
        strategy to place what is missing, then reads the venue again, and confirms only
        where that one reading shows both no risk-increasing order and full cover. While
        an instrument is not covered, its plain closing orders other than stops are
        withdrawn to leave room for the stop. Only a gate that lets no order out at all, for
        reasons that do not pass while this node runs, lets the stop be confirmed without
        the cover, said at ERROR.

        A run that ends meanwhile withdraws nothing any more: what is left then is left."""

        deadline = asyncio.get_running_loop().time() + timeout_secs
        declares = self._declares_venue_protection(strategies)
        if declares:
            # Until it is confirmed, this stop has not seen the cover hold: whatever ends it
            # before then -- a failure, a cancel, a venue that cannot be read -- leaves that.
            # A reading in between that shows the cover does not settle it, as an order
            # that adds risk may fill before it is withdrawn.
            self._uncovered_preserves.add(deployment_instance_id)
        while asyncio.get_running_loop().time() < deadline:
            if declares:
                self._repair_protection(deployment_instance_id, strategies)
            positions, orders = self._open_venue_state(runtime)
            held = self._without_dust(deployment_instance_id, runtime, positions)
            unprotected = (
                self._uncovered_to_protect(deployment_instance_id, runtime, strategies, held)
                if declares and held
                else frozenset()
            )
            exempt = None
            if unprotected:
                exempt = self._protection_out_of_reach(deployment_instance_id)
            risk_increasing = self._risk_increasing_orders(
                deployment_instance_id,
                runtime,
                orders,
                frozenset() if exempt is not None else unprotected,
            )
            if not risk_increasing and (not unprotected or exempt is not None):
                if exempt is not None:
                    _log.error(
                        "nt_shutdown_preserve_unprotected",
                        deployment_instance_id=deployment_instance_id,
                        reason_code=exempt,
                        can_place_protection=False,
                        unprotected_instrument_count=len(unprotected),
                    )
                elif not declares and held:
                    self._warn_protection_unchecked(deployment_instance_id, runtime, held)
                # Confirmed, also where no stop could be placed for reasons that are certain.
                self._uncovered_preserves.discard(deployment_instance_id)
                _log.info(
                    "nt_shutdown_preserve_confirmed",
                    deployment_instance_id=deployment_instance_id,
                    protective_order_count=len(orders),
                )
                return
            elif runtime.task.done():
                break
            elif risk_increasing:
                canceler = next(
                    (
                        strategy
                        for strategy in strategies
                        if callable(getattr(strategy, "cancel_order", None))
                    ),
                    None,
                )
                if canceler is None:
                    raise RuntimeError(
                        "shutdown preserve cannot cancel risk-increasing venue orders"
                    )
                discipline = self._cancel_discipline(deployment_instance_id)
                for order in risk_increasing:
                    discipline.cancel(canceler, order)
            await asyncio.sleep(self._shutdown_poll_secs)
        positions, orders = self._open_venue_state(runtime)
        held = self._without_dust(deployment_instance_id, runtime, positions)
        unprotected = (
            self._uncovered_to_protect(deployment_instance_id, runtime, strategies, held)
            if declares and held
            else frozenset()
        )
        risk_increasing = self._risk_increasing_orders(
            deployment_instance_id, runtime, orders, unprotected
        )
        if risk_increasing:
            _log.error(
                "nt_shutdown_preserve_unconfirmed",
                deployment_instance_id=deployment_instance_id,
                risk_increasing_order_count=len(risk_increasing),
                residual_orders=self._cancel_discipline(deployment_instance_id).residual(
                    risk_increasing
                ),
                timeout_secs=timeout_secs,
            )
        ended = runtime.task.done()
        if unprotected:
            if ended:
                # Nothing runs that could place the stops: the next stop must not pass.
                self._unprotected_preserves.add(deployment_instance_id)
            _log.error(
                "nt_shutdown_preserve_unprotected",
                deployment_instance_id=deployment_instance_id,
                can_place_protection=not ended,
                unprotected_instrument_count=len(unprotected),
                node_ended=ended,
                timeout_secs=timeout_secs,
            )
            raise EngineStopUnprotected(node_ended=ended)
        if ended:
            raise RuntimeError(
                "the node's run ended with risk-increasing orders still open at the venue"
            )
        raise RuntimeError("shutdown preserve confirmation timed out")

    def _uncovered_to_protect(
        self, deployment_instance_id: str, runtime: _NodeRuntime, strategies: tuple, held: list
    ) -> frozenset[str]:
        """The instruments of ``held`` without full cover that a strategy places stops for.

        The runner's own dust rule exempts a holding only on a venue that counts dust as
        flat, and prices it as the runner does; the strategy prices it at its newest bar,
        on every venue, and places no stop for a holding it finds too small for any order.
        Waiting for that stop would never end, so an instrument its strategy says it holds
        dust on (``needs_protection`` false) is not waited for, and that is said -- but only
        where the runner, by its own price and the venue's minimums, finds that holding too
        small for any order as well. A bar the strategy priced it at may be old: where the
        runner finds the holding tradable, or cannot tell, it is waited for, and that is
        said. One a strategy does not answer for, or cannot, is waited for too."""
        unprotected = self._unprotected_instruments(deployment_instance_id, runtime, held)
        said_small: set[str] = set()
        for strategy in strategies:
            needs = getattr(strategy, "needs_protection", None)
            if not callable(needs):
                continue
            for instrument_id in unprotected - said_small:
                try:
                    if needs(instrument_id) is False:
                        said_small.add(instrument_id)
                except Exception as exc:  # noqa: BLE001 - not told is to be protected
                    _log.error(
                        "nt_position_protection_need_unjudged",
                        deployment_instance_id=deployment_instance_id,
                        instrument_id=instrument_id,
                        error_type=type(exc).__name__,
                    )
        left = frozenset(said_small) & self._too_small_for_an_order(deployment_instance_id, runtime)
        disputed = frozenset(said_small) - left
        if (left, disputed) != self._dust_left_said.get(deployment_instance_id):
            self._dust_left_said[deployment_instance_id] = (left, disputed)
            if left:
                _log.warning(
                    "nt_shutdown_preserve_dust_left_unprotected",
                    deployment_instance_id=deployment_instance_id,
                    instrument_count=len(left),
                    instrument_ids=sorted(left),
                )
            if disputed:
                _log.warning(
                    "nt_shutdown_preserve_dust_not_confirmed",
                    deployment_instance_id=deployment_instance_id,
                    instrument_count=len(disputed),
                    instrument_ids=sorted(disputed),
                )
        return frozenset(unprotected - left)

    def _too_small_for_an_order(
        self, deployment_instance_id: str, runtime: _NodeRuntime
    ) -> frozenset[str]:
        """The instruments whose holding the runner itself finds too small for any order, on
        any venue. One it cannot judge is not among them."""
        judge = getattr(self._portfolio_snapshot_provider, "positions_too_small", None)
        if not callable(judge):
            return frozenset()
        try:
            return frozenset(judge(runtime))
        except Exception as exc:  # noqa: BLE001 - unjudged is not too small
            _log.error(
                "nt_position_dust_unjudged",
                deployment_instance_id=deployment_instance_id,
                error_type=type(exc).__name__,
            )
            return frozenset()

    @staticmethod
    def _declares_venue_protection(strategies: tuple) -> bool:
        """Whether a strategy of the node says that it rests stops at the venue for what
        it holds. A strategy that says nothing of it makes no such promise."""
        for strategy in strategies:
            declared = getattr(strategy, "rests_exchange_protection", None)
            if not callable(declared):
                continue
            try:
                if declared() is True:
                    return True
            except Exception:  # noqa: BLE001 - one that cannot say is held to the promise
                return True
        return False

    @staticmethod
    def _repair_protection(deployment_instance_id: str, strategies: tuple) -> None:
        """Ask each strategy to place the stops it is missing. Its failure is said and the
        stop goes on: what the venue then shows is what is judged."""
        for strategy in strategies:
            repair = getattr(strategy, "repair_protection", None)
            if not callable(repair):
                continue
            try:
                repair()
            except Exception as exc:  # noqa: BLE001 - the cover is judged from the venue
                _log.error(
                    "nt_shutdown_protection_repair_failed",
                    deployment_instance_id=deployment_instance_id,
                    strategy=type(strategy).__name__,
                    error_type=type(exc).__name__,
                )

    def _protection_out_of_reach(self, deployment_instance_id: str) -> str | None:
        """Why no stop could be placed while this node runs, where that is certain: it was
        never released and a newer signed command replaced it, or it waits for its release
        and nothing but a release would let a stop out. None otherwise, also where the gate
        cannot be read."""
        boundary = self._close_gate(deployment_instance_id)
        if boundary is None:
            return None
        reason_code = boundary.close_refusal()
        return reason_code if reason_code in _PROTECTION_OUT_OF_REACH else None

    def _warn_protection_unchecked(
        self, deployment_instance_id: str, runtime: _NodeRuntime, held: list
    ) -> None:
        """Say that a stop keeps positions it did not check the cover of: the strategy makes
        no promise to rest stops at the venue."""
        if self._unprotected_instruments(deployment_instance_id, runtime, held, quiet=True):
            _log.warning(
                "nt_shutdown_preserve_protection_unchecked",
                deployment_instance_id=deployment_instance_id,
                position_count=len(held),
            )

    async def _flatten_and_confirm_shutdown(
        self,
        deployment_instance_id: str,
        runtime: _NodeRuntime,
        strategies: tuple,
        *,
        timeout_secs: float,
    ) -> None:
        """Cancel, flatten and require a stable zero venue cache before disposal.

        Once the run is over nothing is cancelled or closed any more, and nothing changes
        in the cache: it is flat already, or the flatten will not be finished.

        While something is held, no order that protects it is withdrawn, and no close asked
        for, unless the order gate would let a close out at that moment. The gate may shut in
        between, with a newer signed command for one, so it is asked before each of them."""

        deadline = asyncio.get_running_loop().time() + timeout_secs
        protection_withdrawn = False
        stable_polls = 0
        last_close_request: float | None = None
        while asyncio.get_running_loop().time() < deadline:
            now = asyncio.get_running_loop().time()
            over = runtime.task.done()
            positions, orders = self._open_venue_state(runtime)
            positions = self._without_dust(deployment_instance_id, runtime, positions)
            if over and (positions or orders):
                raise EngineFlattenUnfinished
            if not positions and not orders:
                stable_polls = self._shutdown_stable_polls if over else stable_polls + 1
                if stable_polls >= self._shutdown_stable_polls:
                    self._log_flatten_confirmed(deployment_instance_id)
                    return
                await asyncio.sleep(self._shutdown_poll_secs)
                continue

            stable_polls = 0
            instrument_ids = self._instrument_ids(positions, orders)
            if not instrument_ids:
                raise RuntimeError("shutdown venue state has no instrument identity")
            # Two sets: what is to be withdrawn, and every order that may still trade. A close
            # on its way only reduces and is waited for, not withdrawn; but while it may still
            # fill, no other close is asked for -- the position counts as flat to ask for one
            # only once the second set is empty.
            resting, on_the_way = self._resting_and_adding(deployment_instance_id, runtime, orders)
            to_withdraw = resting + on_the_way

            # Resting protection is canceled before the close so Binance does not
            # reject the exact reduce-only market close with -2022. A just-submitted
            # close gets a short acknowledgement window before any cancellation retry.
            close_ack_pending = (
                last_close_request is not None
                and now - last_close_request < self._shutdown_close_retry_secs
            )
            if to_withdraw and not close_ack_pending:
                canceler = self._canceler(strategies)
                if canceler is None:
                    raise RuntimeError("shutdown flatten cannot cancel venue orders")
                # One by one rather than cancel_all_orders, which would carry every
                # order past what the venue last said about it.
                discipline = self._cancel_discipline(deployment_instance_id)
                protective: list = []
                if positions and self._close_gate(deployment_instance_id) is not None:
                    # What could add risk goes first, and whatever the gate says of a close.
                    # A stop that guards the position is asked for first even where the
                    # capacity rule cannot prove it only reduces: withdrawn while no close
                    # would go out, it would leave the position with neither.
                    adding = self._risk_increasing_orders(deployment_instance_id, runtime, resting)
                    kept = [o for o in resting if all(o is not other for other in adding)]
                    candidates = adding + on_the_way
                    guarding = [o for o in candidates if self._may_guard(runtime, o)]
                    to_withdraw = [o for o in candidates if all(o is not g for g in guarding)]
                    protective = guarding + kept
                for order in to_withdraw:
                    discipline.cancel(canceler, order)
                for order in protective:
                    self._require_close_admitted(
                        deployment_instance_id, protection_withdrawn, positions
                    )
                    if discipline.cancel(canceler, order):
                        protection_withdrawn = True
            elif not orders and positions and not close_ack_pending:
                self._require_close_admitted(
                    deployment_instance_id, protection_withdrawn, positions
                )
                await self.flatten_positions(deployment_instance_id, "shutdown_policy")
                last_close_request = now
            await asyncio.sleep(self._shutdown_poll_secs)
        positions, orders = self._open_venue_state(runtime)
        positions = self._without_dust(deployment_instance_id, runtime, positions)
        if runtime.task.done() and not positions and not orders:
            self._log_flatten_confirmed(deployment_instance_id)
            return
        _log.error(
            "nt_shutdown_flatten_unconfirmed",
            deployment_instance_id=deployment_instance_id,
            position_count=len(positions),
            order_count=len(orders),
            residual_orders=self._cancel_discipline(deployment_instance_id).residual(orders),
            timeout_secs=timeout_secs,
        )
        raise RuntimeError("shutdown flatten confirmation timed out")

    @staticmethod
    def _may_guard(runtime: _NodeRuntime, order: Any) -> bool:
        """Whether ``order`` may be a stop that protects the position it closes. One that
        cannot be judged may be."""
        from custos.engines.nautilus.runner_safety import NautilusCachedOrderSemantics

        try:
            return NautilusCachedOrderSemantics(runtime.cache).order_is_protective_stop(order)
        except Exception:  # noqa: BLE001 - asked about before it is withdrawn, to be safe
            return True

    def _close_gate(self, deployment_instance_id: str) -> RunnerReservationBoundary | None:
        """The boundary of an instance whose orders wait for a signed release, if it has one.
        A lane without that gate has nothing to ask, and its stop goes as it always did."""
        boundary = self._runner_safety_boundaries.get(deployment_instance_id)
        gated = getattr(boundary, "platform_opening_gate", None) is not None
        return boundary if gated and callable(getattr(boundary, "close_refusal", None)) else None

    def _require_close_admitted(
        self, deployment_instance_id: str, protection_withdrawn: bool, positions: list
    ) -> None:
        """Raise unless the order gate would let a close out now, in the form the close
        would take: a strategy that would close with a plain order is asked about one."""
        boundary = self._close_gate(deployment_instance_id)
        if boundary is None:
            return
        runtime = self._active_nodes.get(deployment_instance_id)
        strategies = runtime.strategies if runtime is not None else ()
        plain = self._close_would_be_plain(deployment_instance_id, strategies, positions)
        reason_code = boundary.close_refusal(plain=plain)
        if reason_code is None:
            return
        position_protected = self._positions_protected(deployment_instance_id)
        _log.error(
            "nt_shutdown_flatten_not_admitted",
            deployment_instance_id=deployment_instance_id,
            reason_code=reason_code,
            protection_withdrawn=protection_withdrawn,
            position_protected=position_protected,
        )
        raise EngineFlattenNotAdmitted(
            reason_code,
            protection_withdrawn=protection_withdrawn,
            position_protected=position_protected,
        )

    @staticmethod
    def _close_would_be_plain(
        deployment_instance_id: str, strategies: tuple, positions: list
    ) -> bool:
        """Whether the close the host would ask for now could go out as a plain order.

        Bound to the close :meth:`_request_close` calls: a strategy with a close that falls
        back to a plain order answers for it when it can say what it would send, and is taken
        to send a plain one when it cannot; NautilusTrader's own close is reduce-only."""
        instrument_ids = {position.instrument_id for position in positions}
        for strategy in strategies:
            if not callable(getattr(strategy, "close_all_positions_with_fallback", None)):
                continue
            plans = getattr(strategy, "plans_plain_close", None)
            if not callable(plans):
                return True
            for instrument_id in instrument_ids:
                try:
                    if plans(instrument_id):
                        return True
                except Exception as exc:  # noqa: BLE001 - one that cannot say may be plain
                    _log.error(
                        "nt_shutdown_close_form_unjudged",
                        deployment_instance_id=deployment_instance_id,
                        strategy=type(strategy).__name__,
                        error_type=type(exc).__name__,
                    )
                    return True
        return False

    def takeover_protection_confirmed(
        self, instance: str, confirmed: Callable[[Any], bool]
    ) -> bool:
        """For a declared venue stop, require cover on both the node and the fresh account."""
        runtime = self._active_nodes.get(instance)
        if runtime is None:
            return False
        if not self._declares_venue_protection(runtime.strategies):
            return True
        return self._positions_protected(instance, confirmed=confirmed)

    def _positions_protected(
        self, deployment_instance_id: str, *, confirmed: Callable[[Any], bool] | None = None
    ) -> bool:
        """Whether stops for all of every position held rest at the venue now. False too where
        that cannot be told."""
        runtime = self._active_nodes.get(deployment_instance_id)
        if runtime is None:
            return False
        try:
            positions = list(runtime.cache.positions_open())
        except Exception as exc:  # noqa: BLE001 - not told is not protected
            _log.error(
                "nt_position_protection_unjudged",
                deployment_instance_id=deployment_instance_id,
                error_type=type(exc).__name__,
            )
            return False
        held = self._without_dust(deployment_instance_id, runtime, positions)
        return not self._unprotected_instruments(
            deployment_instance_id, runtime, held, confirmed=confirmed
        )

    def _unprotected_instruments(
        self,
        deployment_instance_id: str,
        runtime: _NodeRuntime,
        held: list,
        *,
        quiet: bool = False,
        confirmed: Callable[[Any], bool] | None = None,
    ) -> frozenset[str]:
        """The instruments of ``held`` that stops resting at the venue do not cover.

        Judged per instrument, so one stop is never counted for two positions: an instrument
        with more than one open position is not covered, whatever rests on it. One that
        cannot be judged is not covered either."""
        from custos.engines.nautilus.runner_safety import NautilusCachedOrderSemantics

        semantics = NautilusCachedOrderSemantics(runtime.cache)
        by_instrument: dict[str, list] = {}
        for position in held:
            by_instrument.setdefault(str(position.instrument_id), []).append(position)
        unprotected = set()
        for instrument_id, positions in by_instrument.items():
            try:
                if len(positions) != 1:
                    raise RuntimeError("more than one open position on the instrument")
                if semantics.position_is_protected(positions[0], confirmed=confirmed):
                    continue
            except Exception as exc:  # noqa: BLE001 - not told is not protected
                if not quiet:
                    _log.error(
                        "nt_position_protection_unjudged",
                        deployment_instance_id=deployment_instance_id,
                        instrument_id=instrument_id,
                        error_type=type(exc).__name__,
                    )
            unprotected.add(instrument_id)
        return frozenset(unprotected)

    def stop_residue(self, deployment_instance_id: str) -> dict[str, int] | None:
        """What a stop has yet to see withdrawn, counted by why each order is still open.

        Empty once the node is gone: a confirmed stop leaves nothing it was asked to
        withdraw, and protection a preserve stop keeps is not residue. None when the
        venue state cannot be read, or was not by the node that is gone, or a flatten was cut
        short.
        """
        runtime = self._active_nodes.get(deployment_instance_id)
        if runtime is None or runtime.task.done():
            unknown = deployment_instance_id in self._stopped_unread
            return None if unknown or self.flatten_unfinished(deployment_instance_id) else {}
        policy = self._shutdown_policies.get(deployment_instance_id)
        try:
            _positions, orders = self._open_venue_state(runtime)
        except RuntimeError:
            return None
        if policy is None or policy.position_policy != "flatten":
            orders = self._risk_increasing_orders(deployment_instance_id, runtime, orders)
        return self._cancel_discipline(deployment_instance_id).residual(orders)

    def stop_dust(self, deployment_instance_id: str) -> list[dict[str, str | None]] | None:
        """The dust a stop leaves behind: no order could take it, so it outlives the stop.

        Read now while the node is still held; once it is released, as read just
        before. None when it could not be read.
        """
        runtime = self._active_nodes.get(deployment_instance_id)
        if runtime is not None and not runtime.task.done():
            return self._dust_rows(deployment_instance_id, runtime)
        return self._dust_at_stop.get(deployment_instance_id)

    def _dust_rows(
        self, deployment_instance_id: str, runtime: _NodeRuntime
    ) -> list[dict[str, str | None]] | None:
        try:
            snapshot = self._portfolio_snapshot_provider.snapshot(
                runtime, currency=self._settlement_currencies.get(deployment_instance_id)
            )
            return [holding.row() for holding in snapshot.dust]
        except Exception as exc:  # noqa: BLE001 - a stop's summary must still be written
            _log.warning(
                "nt_stop_dust_unreadable",
                deployment_instance_id=deployment_instance_id,
                error_type=type(exc).__name__,
            )
            return None

    def _position_dust_rows(
        self, deployment_instance_id: str, runtime: _NodeRuntime
    ) -> list[dict[str, str | None]] | None:
        try:
            dust = self._portfolio_snapshot_provider.position_dust(runtime)
        except Exception as exc:  # noqa: BLE001 - a stop's summary must still be written
            _log.warning(
                "nt_stop_dust_unreadable",
                deployment_instance_id=deployment_instance_id,
                error_type=type(exc).__name__,
            )
            return None
        return [holding.row() for holding in dust.values()]

    def _without_dust(self, deployment_instance_id: str, runtime: _NodeRuntime, positions: list):
        """The positions an order could still close: dust counts as flat.

        No order can close dust, so waiting for it to go would never confirm, and
        asking for it to be closed would only be refused. A judgement that cannot be
        made counts every position as real.
        """
        if not positions:
            return positions
        try:
            dust = self._portfolio_snapshot_provider.position_dust(runtime)
        except Exception as exc:  # noqa: BLE001 - unjudged counts as real
            _log.error(
                "nt_position_dust_unjudged",
                deployment_instance_id=deployment_instance_id,
                error_type=type(exc).__name__,
            )
            return positions
        return [position for position in positions if str(position.instrument_id) not in dust]

    def attached(self, deployment_instance_id: str) -> bool:
        # Answered from the live node registry rather than the authority record:
        # only the former holds a running node, and it is dropped both by stop and
        # by a node loop that ended on its own. Neither survives this process, and
        # neither should — an instance nobody is holding must be deployed, not
        # reconfigured.
        #
        # The run task is checked too, because the registry is cleaned by a done
        # callback and a callback is scheduled rather than immediate. Between a
        # node loop finishing and that cleanup there is an entry with nothing
        # running behind it, and reporting it as held is the same false success
        # this query exists to prevent.
        runtime = self._active_nodes.get(deployment_instance_id)
        return runtime is not None and not runtime.task.done()

    def _opens_under_release(
        self, spec: Mapping[str, Any], trading_mode: str, boundary: object
    ) -> bool:
        """Whether this run sends no order before its signed release, and could be settled
        with its account and taken over after a restart."""
        return (
            takes_a_position_over(spec, trading_mode)
            and self._state_store is not None
            and getattr(boundary, "platform_opening_gate", None) is not None
        )

    async def wait_ready(
        self,
        authority: EngineLifecycleAuthority,
        *,
        timeout_secs: float,
    ) -> EngineReadyReceipt:
        instance_id = str(authority.deployment_instance_id)
        deadline = asyncio.get_running_loop().time() + timeout_secs
        while asyncio.get_running_loop().time() < deadline:
            if self._lifecycle_authorities.get(instance_id) != authority:
                raise RuntimeError("engine readiness authority differs from deployed instance")
            runtime = self._active_nodes.get(instance_id)
            if runtime is None:
                leverage = self._leverage_findings.get(instance_id)
                if leverage is not None:
                    raise leverage.refusal()
                raise RuntimeError("engine task exited before readiness")
            if (
                authority.trading_mode == "live"
                and instance_id not in self._papertrade_runtimes
                and not runtime.opens_under_release
            ):
                raise RuntimeError(
                    "live is closed for a deployment that no opening release holds back "
                    "or that could not take its position over after a restart"
                )
            checks = await self._readiness_checks(authority, runtime)
            if checks.ready:
                runtime.seen.ready = True
                self._remember_kept_risk_state(authority, runtime)
                # Its start took over what an earlier run's flatten may have left open.
                self._unfinished_flattens.discard(instance_id)
                self._unprotected_preserves.discard(instance_id)
                self._uncovered_preserves.discard(instance_id)
                return EngineReadyReceipt.from_authority(
                    authority,
                    checks=checks,
                    ready_at_ns=time.time_ns(),
                )
            await asyncio.sleep(min(0.05, max(0.001, timeout_secs / 10)))
        raise TimeoutError("engine did not satisfy readiness before the deadline")

    async def deployment_ready(self, deployment_instance_id: str) -> bool:
        """Whether this deployment has crossed every ready boundary, asked without waiting.

        The offline lane's exposure guard runs on its own clock and cannot block on
        ``wait_ready``, but it must not question a deployment mid-startup: on 2026-08-01
        it tripped on ``portfolio_equity_missing`` 116ms before the account balance
        arrived, while NautilusTrader was still inside the startup reconciliation it
        announces in advance.

        Deliberately the same computation ``wait_ready`` loops on. A guard that decided
        readiness for itself would be a second opinion about one fact, and the two would
        drift apart the first time either changed.

        An unknown deployment is not ready -- fail closed on this side too.
        """
        authority = self._lifecycle_authorities.get(deployment_instance_id)
        runtime = self._active_nodes.get(deployment_instance_id)
        if authority is None or runtime is None:
            return False
        checks = await self._readiness_checks(authority, runtime)
        if checks.ready:
            runtime.seen.ready = True
        return checks.ready

    async def _readiness_checks(
        self,
        authority: EngineLifecycleAuthority,
        runtime: _NodeRuntime,
    ) -> EngineReadinessChecks:
        """Ask the engine what it has actually finished, field by field.

        Every field here used to be derivable from the deployment's trading mode, which
        is to say from what it was asked to do rather than from what it did. Three of the
        seven were: see the tests for what each one now proves.

        One of them is now weaker than it was. 2.0 exposes no execution engine to ask
        whether reconciliation is on, so this reports what the builder was told rather
        than what the engine confirms. That is the deployment's configuration, not its
        behaviour -- the plan records the narrowing.
        """
        connectivity = await self.check_engine_connected(str(authority.deployment_instance_id))
        portfolio = runtime.portfolio

        # Reaching Running is the closest thing to a reconciliation receipt 2.0 offers:
        # the node enters that state in ``finish_startup_trader``, after the connect
        # phase and after the trader has started. A failed reconciliation aborts
        # startup instead, so a Running node means the step was passed -- either
        # reconciled, or legitimately skipped.
        node_running = runtime.is_running
        strategies = runtime.strategies

        # Skipping is only legitimate in sandbox, which fills locally against live
        # prices and has no exchange account to reconcile against (see
        # ``_build_exec_plan``). On testnet and live it is a misconfiguration, and
        # the node starts either way -- so passing it needs its own check.
        reconciliation_required = authority.trading_mode != "sandbox"
        reconciliation_enabled = runtime.reconciliation_enabled

        # The exposure guard asks ``get_open_notional`` the moment this says ready, and
        # that raises unless the snapshot is reliable. Leaving valuation out of the
        # boundary is what let the guard trip on data still in flight: the wait added on
        # 2026-08-01 waits for exactly this answer, so the answer has to include the
        # thing it was waiting for. Otherwise the same failure returns under a different
        # reason -- equity missing then, marks missing now, and any position at all is
        # enough to need a price that a fresh subscription has not delivered yet.
        valuation = self._portfolio_snapshot_provider.snapshot(
            runtime, currency=self._declared_currency(str(authority.deployment_instance_id))
        )

        if authority.trading_mode == "sandbox" and not reconciliation_enabled:
            # LiveNode sets is_initialized() during venue reconciliation. A
            # simulated account skips it, so require its actual venue account.
            from nautilus_trader.model import Venue

            initialized = (
                node_running
                and portfolio is not None
                and valuation.reliable
                and valuation.venue is not None
                and portfolio.account(Venue(valuation.venue)) is not None
            )
        else:
            initialized = portfolio is not None and portfolio.is_initialized() is True

        return EngineReadinessChecks(
            node_task_alive=not runtime.task.done(),
            data_connectivity_ready=connectivity.data_connected,
            execution_connectivity_ready=connectivity.exec_connected,
            portfolio_initialized=initialized,
            portfolio_valuation_ready=valuation.reliable,
            reconciliation_initialized=(
                node_running and (reconciliation_enabled or not reconciliation_required)
            ),
            strategy_accepting_lifecycle=bool(strategies)
            and all(strategy.is_running() is True for strategy in strategies)
            and (
                str(authority.deployment_instance_id) not in self._papertrade_runtimes
                or all(strategy.is_ready() for strategy in strategies)
            ),
            mandatory_capabilities_active=(
                authority.trading_mode in {"sandbox", "testnet"}
                or (
                    str(authority.deployment_instance_id) in self._runner_safety_boundaries
                    and str(authority.deployment_instance_id) in self._runner_fact_contexts
                    and str(authority.deployment_instance_id) not in self._event_forwarding_failures
                )
            ),
        )

    async def wait_terminal(
        self,
        authority: EngineLifecycleAuthority,
    ) -> EngineTerminalEvent:
        instance_id = str(authority.deployment_instance_id)
        if self._lifecycle_authorities.get(instance_id) != authority:
            raise RuntimeError("engine terminal authority differs from deployed instance")
        runtime = self._active_nodes.get(instance_id)
        if runtime is None:
            return EngineTerminalEvent.from_authority(
                authority,
                reason_code="engine_task_missing",
                retryable=True,
            )
        task = runtime.task
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # The shield exists to separate "the node was cancelled" from "whoever was
            # waiting was cancelled". Both raise here, and only the first is a terminal
            # event. Reporting the second restarts a healthy engine -- and swallowing
            # the cancel instead of propagating it leaves the supervision task alive,
            # so the gather that follows a shutdown never finishes.
            if not task.done():
                raise
        except Exception:  # noqa: BLE001 - reason is deliberately sanitized
            pass
        return EngineTerminalEvent.from_authority(
            authority,
            reason_code=self._terminal_reason(task),
            retryable=True,
        )

    @staticmethod
    def _terminal_reason(task: asyncio.Task[object]) -> str:
        """How the node task ended, read from the task rather than from how we woke."""
        if task.cancelled():
            return "engine_task_cancelled"
        if task.exception() is not None:
            return "engine_task_failed"
        return "engine_task_exited"

    async def close(self) -> None:
        instances = dict.fromkeys((*self._active_nodes, *self._okx_ledger_slots))
        if self._papertrade_opening is not None:
            instances[self._papertrade_opening[0]] = None
        for deployment_instance_id in instances:
            await self.stop(deployment_instance_id)

    def runner_fact_deployments(self) -> tuple[RunnerFactDeployment, ...]:
        return tuple(context[0] for context in self._runner_fact_contexts.values())

    async def runner_fact_observation_token(
        self, authority: RunnerFactAuthority
    ) -> RunnerFactObservationToken:
        instance = str(authority.deployment_instance_id)
        context = self._runner_fact_contexts.get(instance)
        runtime = self._active_nodes.get(instance)
        lifecycle = self._lifecycle_authorities.get(instance)
        boundary = self._runner_safety_boundaries.get(instance)
        if (
            context is None
            or context[0].authority != authority
            or runtime is None
            or runtime.task.done()
            or instance in self._stopping
            or boundary is None
            or lifecycle is None
            or boundary.platform_opening_gate is None
            or boundary.platform_opening_gate.authority != lifecycle
        ):
            raise RunnerFactObservationRetired("risk observation source is not current")
        observation_epoch = self._opening_observation_epochs.get(instance, 0)
        try:
            desired = await boundary.platform_opening_gate.current_observation_desired()
        except Exception as exc:
            raise RunnerFactObservationRetired(
                "risk observation durable authority is unavailable"
            ) from exc
        if (
            self._active_nodes.get(instance) is not runtime
            or runtime.task.done()
            or self._runner_fact_contexts.get(instance) is not context
            or instance in self._stopping
            or self._lifecycle_authorities.get(instance) != lifecycle
            or self._opening_observation_epochs.get(instance, 0) != observation_epoch
        ):
            raise RunnerFactObservationRetired("risk observation retired during authority read")
        if (
            desired.command.tenant_id != authority.tenant_id
            or desired.command.runner_id != authority.runner_id
        ):
            raise RunnerFactObservationRetired("risk observation signer scope changed")
        return RunnerFactObservationToken(
            desired.command_fingerprint,
            id(runtime),
            self._opening_observation_epochs.get(instance, 0),
        )

    def _retire_opening_observation(self, instance):
        with self._opening_observation_lock:
            self._papertrade_opening_reads.pop(instance, None)
            self._opening_observation_epochs[instance] = (
                self._opening_observation_epochs.get(instance, 0) + 1
            )
            fence = self._opening_observation_fences.get(instance)
            if fence is not None:
                fence.epoch = self._opening_observation_epochs[instance]

    async def _run_node_for_opening(self, instance, node, ledger_slot=None):
        try:
            return await node.run_async()
        finally:
            self._retire_captured_okx_ledger_slot(instance, ledger_slot, "run_exited")
            # Retire the native-free proof before Task.done can become true.
            self._retire_opening_observation(instance)

    async def runner_fact_opening_observation_owner(self, authority, token):
        from custos.core.platform_opening_observation import PlatformOpeningObservation

        if await self.runner_fact_observation_token(authority) != token:
            raise RunnerFactObservationRetired("opening observation ownership is retired")
        return PlatformOpeningObservation._capture(self, authority, token)

    async def runner_fact_opening_process_lease(
        self, authority: RunnerFactAuthority, token: RunnerFactObservationToken
    ) -> PlatformProcessLease:
        if await self.runner_fact_observation_token(authority) != token:
            raise RunnerFactObservationRetired("opening process observation is retired")
        lease = self._platform_process_leases.get(str(authority.deployment_instance_id))
        if lease is None or lease.authority != self._lifecycle_authorities.get(
            str(authority.deployment_instance_id)
        ):
            raise RunnerFactObservationRetired("opening process has no registered held lease")
        await asyncio.to_thread(lease.assert_current)
        if await self.runner_fact_observation_token(authority) != token:
            raise RunnerFactObservationRetired("opening process changed during lease verification")
        return lease

    async def release_confirmed_papertrade(self, observation, authenticator) -> bool:
        """Apply the MODE confirmation to this live Native handle under its original lease."""
        from custos.core.opening_release_state import require_native_confirmation

        authority = observation.authority
        instance = str(authority.deployment_instance_id)
        opening = self._papertrade_runtimes.get(instance)
        runtime = self._active_nodes.get(instance)
        if opening is None or runtime is None or opening.execution_released:
            return False
        if self._state_store is None or observation.native is None:
            raise RunnerFactObservationRetired(
                "Papertrade release requires a fresh held observation"
            )

        owner = await self.runner_fact_opening_observation_owner(authority, observation.token)
        lease = owner.process_lease
        if (
            lease._store is not self._state_store
            or self._papertrade_runtimes.get(instance) is not opening
            or self._active_nodes.get(instance) is not runtime
            or instance in self._stopping
            or instance in self._opening_fact_reads
        ):
            raise RunnerFactObservationRetired("Papertrade release source changed")
        try:
            with (
                self._state_store.opening_control_action(lease.authority) as connection,
                owner.hold(lease.authority),
            ):
                owner.require_inventory(observation.inventory)
                if not require_native_confirmation(
                    self._state_store, connection, lease, observation, authenticator
                ):
                    return False
                if (
                    self._state_store._opening_gate_state(connection, lease.authority, lease)
                    != "released"
                ):
                    raise RunnerFactObservationRetired("Papertrade opening permission is absent")
                owner.assert_current()
                opening._release_execution_hold(lease, runtime.task)
        finally:
            if opening.execution_released:
                self._retire_opening_observation(instance)
        return True

    def _opening_fact_read_finished(self, instance: str, task: asyncio.Task) -> None:
        entry = self._opening_fact_reads.get(instance)
        runtime = self._active_nodes.get(instance)
        if (
            entry is not None
            and entry[1] is task
            and (runtime is None or id(runtime) != entry[0].runtime_identity)
        ):
            self._opening_fact_reads.pop(instance, None)
            if not task.cancelled():
                task.exception()

    async def runner_fact_opening_snapshot(self, deployment_instance_id: str) -> tuple[str, dict]:
        from custos.core.opening_inventory_contract import (
            PapertradeCashCapture,
            require_opening_inventory_support,
            require_papertrade_cash_support,
            unavailable_opening_inventory,
        )
        from custos.engines.nautilus.opening_inventory_fact import opening_inventory_observation

        context = self._runner_fact_contexts.get(deployment_instance_id)
        if context is None:
            raise RunnerFactObservationRetired("opening observation has no current signed instance")
        deployment = context[0]
        token = await self.runner_fact_observation_token(deployment.authority)
        lifecycle = self._lifecycle_authorities[deployment_instance_id]
        gate = self._runner_safety_boundaries[deployment_instance_id].platform_opening_gate
        desired = await gate.current_observation_desired()
        connector = deployment.connector

        def unavailable(reason):
            return "awaiting_release", unavailable_opening_inventory(
                deployment.authority, connector, reason
            )

        if desired.command.lifecycle_state != "running":
            return unavailable("source_unavailable")
        papertrade = self._papertrade_runtimes.get(deployment_instance_id)
        native_artifact = self._native_runtime_artifact_identity
        if papertrade is not None:
            if papertrade.execution_released:
                trading_gate = await asyncio.to_thread(gate.current_trading_gate)
                if await self.runner_fact_observation_token(deployment.authority) != token:
                    return unavailable("observation_retired")
                return trading_gate, unavailable_opening_inventory(
                    deployment.authority, connector, "provider_unsupported"
                )
            if native_artifact is None:
                return unavailable("provider_unsupported")
            try:
                require_papertrade_cash_support(
                    native_artifact.artifact_digest, self._capability_receipt.capability_manifest
                )
            except RunnerFactContractError:
                return unavailable("provider_unsupported")
        provider = self._opening_inventory_providers.get(deployment_instance_id)
        if isinstance(provider, InventoryUnavailable):
            return unavailable("provider_unsupported")
        entry = self._opening_fact_reads.get(deployment_instance_id)
        inline = isinstance(provider, BinanceOpeningInventoryCollector)
        if inline and entry is not None and entry[1].done():
            # A capture that outlived its own cycle is too old to carry an equity now.
            self._opening_fact_reads.pop(deployment_instance_id, None)
            if not entry[1].cancelled():
                entry[1].exception()
            entry = None
        if entry is None:
            # A host owns one unfinished venue census, including retired workers.
            # Never cancel to_thread work and free its slot before the worker ends.
            if any(not task.done() for _, task in self._opening_fact_reads.values()):
                return unavailable("collector_busy")
            if papertrade is not None:
                read = papertrade.cash_inventory(
                    deployment.authority, native_artifact.artifact_digest
                )
            else:
                read = self.read_opening_account_inventory(lifecycle)
            task = asyncio.create_task(read)
            self._opening_fact_reads[deployment_instance_id] = (token, task)
            task.add_done_callback(
                lambda done: self._opening_fact_read_finished(deployment_instance_id, done)
            )
            if not inline:
                return unavailable("observation_pending")
            # The equity of this cycle carries the capture's own time, so the capture is
            # awaited here. A slow venue must not hold the heartbeats behind it.
            await asyncio.wait({task}, timeout=_BINANCE_OPENING_READ_SECS)
            if not task.done():
                return unavailable("observation_pending")
            entry = (token, task)
            if await self.runner_fact_observation_token(deployment.authority) != token:
                self._opening_fact_reads.pop(deployment_instance_id, None)
                task.exception()
                return unavailable("observation_retired")
        captured_token, task = entry
        if not task.done():
            return unavailable("observation_pending")
        self._opening_fact_reads.pop(deployment_instance_id, None)
        if captured_token != token:
            if not task.cancelled():
                task.exception()
            return unavailable("observation_retired")
        if task.cancelled():
            return unavailable("source_unavailable")
        observation = task.result()
        if papertrade is not None:
            inventory = observation
            try:
                PapertradeCashCapture.model_validate(inventory["native_capture"]).require_fresh(
                    now=time.time()
                )
            except RunnerFactContractError:
                return unavailable("observation_retired")
        else:
            inventory = (
                dict(observation.inventory)
                if isinstance(
                    observation, (NativeOpeningAccountInventory, BinanceOpeningAccountInventory)
                )
                else opening_inventory_observation(deployment.authority, connector, observation)
            )
        try:
            require_opening_inventory_support(
                inventory, self._capability_receipt.capability_manifest
            )
        except RunnerFactContractError:
            return unavailable("provider_unsupported")
        if papertrade is None:
            return await asyncio.to_thread(gate.current_trading_gate), inventory
        if await self.runner_fact_observation_token(deployment.authority) != token:
            return unavailable("observation_retired")
        capture = PapertradeCashCapture.model_validate(inventory["native_capture"])
        with self._opening_observation_lock:
            if (
                self._papertrade_runtimes.get(deployment_instance_id) is not papertrade
                or deployment_instance_id in self._stopping
                or self._opening_observation_epochs.get(deployment_instance_id, 0)
                != token.observation_epoch
            ):
                return unavailable("observation_retired")
            capture.require_fresh(now=time.time())
            self._papertrade_opening_reads[deployment_instance_id] = PapertradeOpeningRead(
                token,
                sha256(_canonical_json_bytes(inventory)).hexdigest(),
                capture,
                papertrade.risk_increase_until,
            )
        # The local ACK can grant permission before the Native hold is released.
        return "awaiting_release", inventory

    async def runner_fact_risk_snapshot(
        self, deployment_instance_id: str, currency: str
    ) -> tuple[Decimal, list[dict]]:
        # A toolkit difference whose log failed to sign at deploy is asked again here.
        await self._sign_toolkit_difference(deployment_instance_id)
        context = self._runner_fact_contexts.get(deployment_instance_id)
        runtime = self._active_nodes.get(deployment_instance_id)
        if runtime is None or context is None:
            raise RuntimeError(
                f"RunnerFact DeploymentInstance {deployment_instance_id!r} is not active"
            )
        snapshot = self._portfolio_snapshot_provider.snapshot(runtime, currency=currency)
        self._require_signable(deployment_instance_id, snapshot)
        return snapshot.equity, snapshot.runner_fact_rows()

    async def runner_fact_opening_bundle(self, deployment_instance_id: str, currency: str):
        from custos.core.opening_observation import collect_opening_observation

        context = self._runner_fact_contexts.get(deployment_instance_id)
        if context is None or context[0].currency != currency:
            raise RunnerFactObservationRetired("opening bundle has no current deployment")
        return await collect_opening_observation(
            self,
            authority=context[0].authority,
            connector=context[0].connector,
            currency=currency,
            manifest=self._capability_receipt.capability_manifest,
        )

    async def runner_fact_valuation_snapshot(
        self, deployment_instance_id: str, currency: str
    ) -> tuple[Decimal, list[dict]]:
        context = self._runner_fact_contexts.get(deployment_instance_id)
        runtime = self._active_nodes.get(deployment_instance_id)
        if runtime is None or context is None:
            raise RuntimeError(
                f"RunnerFact DeploymentInstance {deployment_instance_id!r} is not active"
            )
        snapshot = self._portfolio_snapshot_provider.snapshot(runtime, currency=currency)
        self._require_signable(deployment_instance_id, snapshot)
        return snapshot.equity, snapshot.valuation_rows()

    async def runner_fact_cash_snapshot(
        self, deployment_instance_id: str, currency: str
    ) -> tuple[Decimal, tuple[dict[str, str], ...]]:
        runtime = self._active_nodes.get(deployment_instance_id)
        if runtime is None or deployment_instance_id not in self._runner_fact_contexts:
            raise RuntimeError("cash inventory requires an active RunnerFact deployment")
        snapshot = self._portfolio_snapshot_provider.snapshot(runtime, currency=currency)
        self._require_signable(deployment_instance_id, snapshot)
        if snapshot.cash_inventory is None:
            raise RuntimeError("cash inventory is unavailable or unreliable")
        return snapshot.equity, snapshot.cash_inventory

    def _require_signable(
        self, deployment_instance_id: str, snapshot: NautilusPortfolioSnapshot
    ) -> None:
        """Refuse a signed valuation the account cannot fully back.

        Safety may leave unpriced dust out; a signed valuation may not, so it is not
        produced, and a signed runtime log says why.
        """
        if not snapshot.reliable:
            raise RuntimeError(f"portfolio snapshot unreliable: {snapshot.unreliable_reason}")
        self._sign_unpriced_dust(deployment_instance_id, snapshot)
        if not snapshot.signable:
            raise RuntimeError("portfolio snapshot unsignable: portfolio_dust_unpriced")

    def _sign_unpriced_dust(
        self, deployment_instance_id: str, snapshot: NautilusPortfolioSnapshot
    ) -> None:
        """Sign the unpriced dust that holds valuations back, once each time it changes."""
        holdings = snapshot.unpriced_dust
        identity = tuple(
            sorted(
                (holding.instrument_id, str(holding.quantity), holding.quantity_source)
                for holding in holdings
            )
        )
        if self._signed_unpriced_dust.get(deployment_instance_id, ()) == identity:
            return
        self._signed_unpriced_dust[deployment_instance_id] = identity
        if not holdings:
            return
        fields = {
            "holdings": [
                {
                    key: value
                    for key, value in holding.row().items()
                    if key not in {"reason", "price"}
                }
                for holding in holdings
            ]
        }
        _log.warning(
            "nt_portfolio_dust_unpriced",
            deployment_instance_id=deployment_instance_id,
            **fields,
        )
        logs = self._runtime_log()
        context = self._runner_fact_contexts.get(deployment_instance_id)
        if logs is None or context is None:
            return
        authority = context[0].authority
        try:
            logs.emit_sync(
                authority,
                level="WARN",
                component="custos.portfolio",
                message="portfolio_dust_unpriced",
                structured_fields=fields,
                correlation_id=runner_fact_event_id(
                    authority.stream_key,
                    "portfolio_dust_unpriced",
                    *(part for entry in identity for part in entry),
                ),
            )
        except Exception as exc:  # noqa: BLE001 - asked again on the next valuation
            self._signed_unpriced_dust.pop(deployment_instance_id, None)
            _log.error(
                "nt_portfolio_dust_fact_failed",
                deployment_instance_id=deployment_instance_id,
                error_type=type(exc).__name__,
            )

    def _runtime_log(self) -> RunnerRuntimeLogPort | None:
        if (
            self._runtime_logs is None
            and self._runner_fact_emitter is not None
            and self._capability_receipt is not None
        ):
            self._runtime_logs = RunnerRuntimeLogEmitter(
                emitter=self._runner_fact_emitter,
                capability=self._capability_receipt,
                redactor=RuntimeLogRedactor(),
            )
        return self._runtime_logs

    async def runner_fact_capital_snapshot(
        self, deployment_instance_id: str, currency: str
    ) -> RunnerCapitalBasisSnapshot:
        runtime = self._active_nodes.get(deployment_instance_id)
        boundary = self._runner_safety_boundaries.get(deployment_instance_id)
        if runtime is None or boundary is None:
            raise RuntimeError("capital basis requires an active, guarded deployment")
        strategies = runtime.strategies
        if len(strategies) != 1:
            raise RuntimeError("capital basis requires exactly one strategy per deployment")
        strategy = strategies[0]
        if self._declared_currency(deployment_instance_id) != currency:
            raise RuntimeError("capital basis currency differs from deployment settlement")
        position = getattr(getattr(strategy, "config", None), "position", None)
        effective = getattr(strategy, "_get_effective_capital", None)
        if position is None or not callable(effective):
            raise RuntimeError("strategy does not expose the canonical capital basis interface")
        exposure = await boundary.exposure_snapshot()
        available = NautilusPortfolioSnapshotProvider.observed_free_balance(runtime, currency)
        sizing = None
        if available is not None or position.capital_mode == "fixed_capital":
            try:
                basis = effective()
                if isinstance(basis, Decimal) and basis.is_finite() and basis >= 0:
                    sizing = str(basis)
            except Exception as exc:  # noqa: BLE001 - retain the venue reading if sizing fails
                _log.warning("nt_sizing_basis_unavailable", error_type=type(exc).__name__)
        return RunnerCapitalBasisSnapshot(
            currency=currency,
            venue_available=str(available) if available is not None else None,
            strategy_sizing_basis=sizing,
            configured_initial_capital=str(position.initial_capital),
            capital_mode=str(position.capital_mode),
            reserved_notional=str(exposure.reserved_notional),
            open_exposure=str(exposure.open_exposure),
            total_exposure=str(exposure.total_exposure),
            max_total_notional=str(exposure.max_total_notional),
            within_policy=bool(exposure.within_policy),
        )

    async def runner_fact_venue_ledger(
        self, deployment_instance_id: str, coverage_from, closed_at
    ) -> VenueLedgerEvidence | OwnedOkxLedgerEvidence:
        context = self._runner_fact_contexts.get(deployment_instance_id)
        if context is None or context[1] is None:
            raise RuntimeError("independent venue ledger is unavailable for this deployment")
        evidence = await context[1].collect(coverage_from, closed_at)
        if (
            context[0].connector in {"okx", "okx_perpetual"}
            and context[0].authority.trading_mode in {"testnet", "live"}
            and not isinstance(evidence, OwnedOkxLedgerEvidence)
        ):
            raise RuntimeError("normal OKX provider returned unowned evidence")
        return evidence

    async def runner_fact_wallet(self, deployment_instance_id: str) -> WalletObservation | None:
        """What this deployment's wallet did since it was last matched, or None without one."""
        context = self._runner_fact_contexts.get(deployment_instance_id)
        observe = getattr(None if context is None else context[1], "observe_wallet", None)
        return await observe() if callable(observe) else None

    def sign_runner_report(self, deployment_instance_id: str, **report: Any) -> None:
        """Put a report on the deployment's signed log; without one it is in the local log."""
        self._sign_standing(deployment_instance_id, **report)

    async def reconfigure(self, spec: dict) -> None:
        """v1 reconfigure: apply runtime-tunable params in place, reject structural.

        A running TradingNode cannot hot-swap its strategy class, venue, or traded
        symbols, so any structural change must go through stop + re-deploy (the
        reconciler owns the credential ref for that). Only changes the caller
        explicitly flags as runtime-tunable (leverage / notional cap) are accepted
        here; today they are logged as intent (live application is a follow-up).
        """
        deployment_instance_id = str(spec.get("deployment_instance_id") or "")
        reconfigure_spec = spec.get("reconfigure") or {}
        if reconfigure_spec.get("runtime_tunable_only"):
            _log.info(
                "nt_reconfigure_runtime_tunable",
                deployment_instance_id=deployment_instance_id,
                params=reconfigure_spec.get("params"),
            )
            return
        raise NotImplementedError(
            f"structural reconfigure of instance {deployment_instance_id!r} "
            "requires stop + re-deploy "
            "(v1 NtTradingNodeHost does not hot-swap strategy / venue / symbol)"
        )

    async def get_open_notional(self, deployment_instance_id: str) -> Decimal:
        """Return current marked notional from the canonical portfolio snapshot."""
        runtime = self._active_nodes.get(deployment_instance_id)
        if runtime is None:
            return Decimal("0")
        snapshot = self._portfolio_snapshot_provider.snapshot(
            runtime, currency=self._declared_currency(deployment_instance_id)
        )
        if not snapshot.reliable:
            raise RuntimeError(f"portfolio snapshot unreliable: {snapshot.unreliable_reason}")
        return snapshot.open_notional

    async def check_engine_connected(self, deployment_instance_id: str) -> ConnectivityState:
        """Data + execution engine connectivity for this spec's node. An unknown
        / not-yet-deployed spec is reported disconnected — a spec the reconciler
        believes is running but has no live node is exactly the zombie case."""
        runtime = self._active_nodes.get(deployment_instance_id)
        if runtime is None:
            return ConnectivityState(
                data_connected=False, exec_connected=False, checked_at_epoch_s=time.time()
            )
        # Both answers come from the node's own state, which is narrower than what
        # 1.x could say. 2.0 exposes no per-client connection query to python at all
        # -- the rust engines keep one but only consult it at startup and shutdown --
        # so what is observable here is that the node reached Running, which it does
        # only after the connect phase passed. A venue that drops mid-run no longer
        # shows up as disconnected; the plan records that narrowing against red line
        # 0.3, and the zombie watchdog reads this as "the node is still up".
        connected = runtime.is_running
        return ConnectivityState(
            data_connected=connected,
            exec_connected=connected,
            checked_at_epoch_s=time.time(),
        )

    async def flatten_positions(self, deployment_instance_id: str, reason: str) -> None:
        """Close every open position for this spec via NT's per-instrument
        ``Strategy.close_all_positions`` — the engine-neutral ``flatten_positions``
        name maps here (NT has no ``flatten_positions``). An unknown spec is a
        logged no-op."""
        runtime = self._active_nodes.get(deployment_instance_id)
        if runtime is None:
            _log.warning(
                "flatten_positions_unknown_instance",
                deployment_instance_id=deployment_instance_id,
                reason=reason,
            )
            return
        papertrade = self._papertrade_runtimes.get(deployment_instance_id)
        if papertrade is not None:
            papertrade.freeze_risk_increase()
        # Before reading the positions, and regardless of what they say: the breaker's
        # freeze only stops new submissions, and an order the venue has already
        # accepted is past that gate. Whether a position is open right now says
        # nothing about it -- a resting entry fills on the next tick and reopens
        # exactly the exposure this is containing. Reduce-only orders stay: they are
        # the position's own protection, which containment wants kept.
        working = self._cancel_risk_increasing_orders(deployment_instance_id, runtime, reason)
        held = list(runtime.cache.positions_open())
        closable = self._without_dust(deployment_instance_id, runtime, held)
        instrument_ids = {position.instrument_id for position in closable}
        if not instrument_ids:
            if working or held:
                # Nothing to close, but something that could reopen, or dust no order
                # can take. The cancel above was a request like any other, and the
                # dust is what reconciliation delivered; confirm against both.
                await self._confirm_containment(deployment_instance_id, runtime, reason)
                return
            # Nothing was contained, and at startup that is not the same as nothing being
            # there: reconciliation may not yet have delivered the account's existing
            # positions, in which case they arrive seconds later untouched. Recording this
            # as a flatten would read as containment and stop anyone from asking further,
            # which is precisely what C9 asks us not to do. An order book that could not
            # be read lands here too -- ``working`` is None then, and unreadable is not
            # clear.
            if working == 0 and deployment_instance_id in self._containment_confirmed:
                _log.info(
                    "nt_containment_still_clear",
                    deployment_instance_id=deployment_instance_id,
                    reason=reason,
                )
                return
            _log.error(
                "nt_flatten_containment_unconfirmed",
                deployment_instance_id=deployment_instance_id,
                reason=reason,
            )
            return
        close_requests = self._request_close(deployment_instance_id, runtime, instrument_ids)
        _log.warning(
            "positions_flattened",
            deployment_instance_id=deployment_instance_id,
            reason=reason,
            instrument_count=len(instrument_ids),
            close_requests=close_requests,
        )
        await self._confirm_containment(deployment_instance_id, runtime, reason)

    def _request_close(
        self, deployment_instance_id: str, runtime: _NodeRuntime, instrument_ids: set
    ) -> int:
        """Ask each strategy to close each instrument, as the account allows; returns how many."""
        discipline = self._cancel_discipline(deployment_instance_id)
        sent = 0
        for strategy in runtime.strategies:
            # NT's own close_all_positions is reduce-only, and a venue that refuses that
            # form refuses it here too -- leaving containment unable to contain at the
            # one moment it must. Toolkit strategies expose a close that drops
            # reduce-only on recorded evidence of that refusal; prefer it when present.
            # Duck-typed, not isinstance: the toolkit is not required of a deployment,
            # and a strategy without it has to keep behaving exactly as before.
            close_with_fallback = getattr(strategy, "close_all_positions_with_fallback", None)
            close = (
                close_with_fallback
                if callable(close_with_fallback)
                else strategy.close_all_positions
            )
            for instrument_id in instrument_ids:
                sent += discipline.close(functools.partial(close, instrument_id))
        return sent

    async def _confirm_containment(
        self,
        deployment_instance_id: str,
        runtime: _NodeRuntime,
        reason: str,
    ) -> None:
        """Read the venue back until it agrees, re-asking for whatever is still there.

        Having sent a close is not the same as the position being gone, and the
        difference is the whole of this deployment's remaining exposure. The
        shutdown path has confirmed its own work this way since it was written;
        containment, which is the more urgent of the two, never did.

        Done means no positions *and* no risk-increasing orders. Reduce-only
        orders are the position's protection and are meant to survive
        containment, so counting them as leftovers would silently undo that.

        A deadline expiring is reported, not raised: this runs inside the
        supervisor's tripped branch, and an exception there travels up into the
        supervision task -- which the daemon treats as grounds to fail the whole
        process. One slow venue would stop every other instance from being
        watched. The breaker stays frozen either way, so new submissions remain
        blocked while this is unresolved.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._containment_confirm_secs
        last_request = loop.time()
        positions: list = []
        risk_increasing: list = []
        while True:
            try:
                positions, orders = self._open_venue_state(runtime)
                resting, on_the_way = self._resting_and_adding(
                    deployment_instance_id, runtime, orders
                )
            except Exception as exc:  # noqa: BLE001 - unreadable is not confirmed
                # Neither "it worked" nor a reason to sit here until the deadline:
                # the cache will not answer, and waiting for it to change its mind
                # only delays the operator hearing about it.
                _log.error(
                    "nt_containment_state_unreadable",
                    deployment_instance_id=deployment_instance_id,
                    reason=reason,
                    error_type=type(exc).__name__,
                )
                return
            positions = self._without_dust(deployment_instance_id, runtime, positions)
            risk_increasing = (
                self._risk_increasing_orders(deployment_instance_id, runtime, resting) + on_the_way
            )
            if not positions and not risk_increasing:
                self._containment_confirmed.add(deployment_instance_id)
                _log.info(
                    "nt_containment_confirmed",
                    deployment_instance_id=deployment_instance_id,
                    reason=reason,
                    protective_order_count=len(resting),
                )
                return
            now = loop.time()
            if now >= deadline or runtime.task.done():
                # A run that is over answers nothing any more: what is open stays open.
                break
            if now - last_request >= self._containment_retry_secs:
                self._retry_containment(deployment_instance_id, runtime, positions, risk_increasing)
                last_request = now
            await asyncio.sleep(self._shutdown_poll_secs)
        _log.error(
            "nt_containment_not_confirmed",
            deployment_instance_id=deployment_instance_id,
            reason=reason,
            position_count=len(positions),
            risk_increasing_order_count=len(risk_increasing),
            residual_orders=self._cancel_discipline(deployment_instance_id).residual(
                risk_increasing
            ),
        )

    def _retry_containment(
        self,
        deployment_instance_id: str,
        runtime: _NodeRuntime,
        positions: list,
        risk_increasing: list,
    ) -> None:
        """Ask again for what is still outstanding, as far as the venue's answers allow."""
        if risk_increasing:
            canceler = self._canceler(runtime.strategies)
            if canceler is not None:
                discipline = self._cancel_discipline(deployment_instance_id)
                for order in risk_increasing:
                    discipline.cancel(canceler, order)
        if positions:
            self._request_close(
                deployment_instance_id, runtime, self._instrument_ids(positions, [])
            )

    @staticmethod
    def _canceler(strategies: tuple):
        return next(
            (
                strategy
                for strategy in strategies
                if callable(getattr(strategy, "cancel_order", None))
            ),
            None,
        )

    def _cancel_risk_increasing_orders(
        self,
        deployment_instance_id: str,
        runtime: _NodeRuntime,
        reason: str,
    ) -> int | None:
        """Withdraw this instance's working orders that could add exposure.

        Same judgement as the preserve shutdown: reduce-only is protection and stays,
        everything else is a way back into the position being contained. Cancelling is
        a request like any other -- this does not claim the venue has withdrawn them,
        only that it was asked, which is why nothing here is logged as confirmation.

        Returns how many risk-increasing orders were found, or ``None`` when the order
        book could not be read. The caller needs those apart: zero means the book is
        clear, ``None`` means nobody knows.
        """
        try:
            _positions, orders = self._open_venue_state(runtime)
            resting, on_the_way = self._resting_and_adding(deployment_instance_id, runtime, orders)
        except Exception as exc:  # noqa: BLE001 - closing the position outranks this
            # Containment's first duty is to close the position. An order list we
            # cannot read must not stop that from happening -- it is reported loudly
            # and the close proceeds, rather than the whole flatten failing on the
            # part that was meant to make it more thorough.
            _log.error(
                "nt_containment_orders_unreadable",
                deployment_instance_id=deployment_instance_id,
                reason=reason,
                error_type=type(exc).__name__,
            )
            return None
        risk_increasing = (
            self._risk_increasing_orders(deployment_instance_id, runtime, resting) + on_the_way
        )
        if not risk_increasing:
            return 0
        canceler = self._canceler(runtime.strategies)
        if canceler is None:
            _log.error(
                "nt_containment_cannot_cancel_risk_increasing_orders",
                deployment_instance_id=deployment_instance_id,
                reason=reason,
                order_count=len(risk_increasing),
            )
            return len(risk_increasing)
        discipline = self._cancel_discipline(deployment_instance_id)
        cancel_requests = sum(discipline.cancel(canceler, order) for order in risk_increasing)
        _log.warning(
            "nt_containment_cancelled_risk_increasing_orders",
            deployment_instance_id=deployment_instance_id,
            reason=reason,
            order_count=len(risk_increasing),
            cancel_requests=cancel_requests,
        )
        return len(risk_increasing)

    async def get_positions(self, deployment_instance_id: str) -> list[PositionSnapshot]:
        """Return positions valued by the canonical portfolio snapshot."""
        runtime = self._active_nodes.get(deployment_instance_id)
        if runtime is None:
            return []
        snapshot = self._portfolio_snapshot_provider.snapshot(
            runtime, currency=self._declared_currency(deployment_instance_id)
        )
        if not snapshot.reliable:
            raise RuntimeError(f"portfolio snapshot unreliable: {snapshot.unreliable_reason}")
        return snapshot.engine_positions()

    async def get_orders(self, deployment_instance_id: str) -> list[OrderSnapshot]:
        """Materialise every open order as a Decimal-only ``OrderSnapshot``."""

        runtime = self._active_nodes.get(deployment_instance_id)
        if runtime is None:
            return []
        snapshots: list[OrderSnapshot] = []
        for order in runtime.cache.orders_open():
            # A market order has no ``price`` attribute at all, so reaching for it
            # raises rather than yielding None. Report the absence instead of
            # inventing a number a reader could mistake for a limit.
            raw_price = getattr(order, "price", None)
            snapshots.append(
                OrderSnapshot(
                    client_order_id=str(order.client_order_id),
                    instrument_id=str(order.instrument_id),
                    side=str(order.side),
                    quantity=Decimal(str(order.quantity)),
                    price=None if raw_price is None else Decimal(str(raw_price)),
                    status=str(order.status),
                )
            )
        return snapshots

    async def get_engine_status(self, deployment_instance_id: str) -> EngineStatus:
        """Return reliable portfolio equity or an explicit degraded snapshot."""
        runtime = self._active_nodes.get(deployment_instance_id)
        if runtime is None:
            return EngineStatus(
                phase="unknown",
                position_count=0,
                order_count=0,
                open_notional=Decimal("0"),
                peak_equity=Decimal("0"),
                current_equity=Decimal("0"),
                drawdown_pct=Decimal("0"),
                reliable=False,
                unreliable_reason="deployment_not_active",
            )
        try:
            orders = list(runtime.cache.orders_open())
        except AttributeError:
            orders = []
        forwarding_failure = self._event_forwarding_failures.get(deployment_instance_id)
        snapshot = self._portfolio_snapshot_provider.snapshot(
            runtime, currency=self._declared_currency(deployment_instance_id)
        )
        # What the cache holds open, dust included, whatever the valuation made of it:
        # a status that could not be valued must not report the account as empty.
        try:
            position_count = len(runtime.cache.positions_open())
        except AttributeError:
            position_count = len(snapshot.positions)
        if forwarding_failure is not None:
            # An event never reached one of the runner's sinks, so a fact is missing or
            # a reservation is still held. Whatever the portfolio says, what this
            # deployment reports about itself no longer matches what happened.
            return EngineStatus(
                phase="degraded",
                position_count=position_count,
                order_count=len(orders),
                open_notional=snapshot.open_notional,
                peak_equity=self._peak_equity.get(deployment_instance_id, Decimal("0")),
                current_equity=snapshot.equity if snapshot.reliable else Decimal("0"),
                drawdown_pct=Decimal("0"),
                reliable=False,
                unreliable_reason=f"runner_event_forwarding_failed:{forwarding_failure}",
                dust=snapshot.dust,
            )
        if not snapshot.reliable:
            return EngineStatus(
                phase="degraded",
                position_count=position_count,
                order_count=len(orders),
                open_notional=snapshot.open_notional,
                peak_equity=self._peak_equity.get(deployment_instance_id, Decimal("0")),
                current_equity=snapshot.equity,
                drawdown_pct=Decimal("0"),
                reliable=False,
                unreliable_reason=snapshot.unreliable_reason,
                dust=snapshot.dust,
            )

        current_equity = snapshot.equity
        peak = self._peak_equity.get(deployment_instance_id, Decimal("0"))
        if current_equity > peak:
            peak = current_equity
            self._peak_equity[deployment_instance_id] = peak
        if peak > 0 and current_equity < peak:
            drawdown_pct = (peak - current_equity) / peak * Decimal("100")
        else:
            drawdown_pct = Decimal("0")
        return EngineStatus(
            phase="running",
            position_count=position_count,
            order_count=len(orders),
            open_notional=snapshot.open_notional,
            peak_equity=peak,
            current_equity=current_equity,
            drawdown_pct=drawdown_pct,
            reliable=True,
            dust=snapshot.dust,
        )

    @staticmethod
    def _trader_id(deployment_instance_id: str) -> str:
        tag = "".join(ch for ch in deployment_instance_id if ch.isalnum())[:20] or "000"
        return f"CUSTOS-{tag}"

    def _on_node_task_done(self, deployment_instance_id: str, task) -> None:
        # A background node loop dying must never be silent — surface the error.
        # Also drop the registry entry so a self-terminated node doesn't linger;
        # guard on task identity so a re-deployed spec_id (new task) isn't cleared
        # by a stale callback.
        runtime = self._active_nodes.get(deployment_instance_id)
        if runtime is not None and runtime.task is task:
            if deployment_instance_id not in self._stopping:
                self._release_ended_node(deployment_instance_id, runtime)
            elif deployment_instance_id not in self._platform_process_leases:
                # The node itself is the stop's to dispose of: it reads the account first.
                self._forget_ended_node(deployment_instance_id)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            _log.error(
                "nt_node_loop_failed",
                deployment_instance_id=deployment_instance_id,
                **_sanitize_exception(exc),
            )
