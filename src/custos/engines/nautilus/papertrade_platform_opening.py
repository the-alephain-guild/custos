"""Prepare a closed Native node for the signed Papertrade target."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast
from uuid import UUID

from custos.core.engine_protocol import (
    ActivatedEngineArtifactV1,
    EngineDeploymentRefused,
    EngineLifecycleAuthority,
)
from custos.core.local_runtime_state import RuntimeAuthorityRegistry, RuntimeStoreIdentity
from custos.core.log import get_logger
from custos.core.native_runtime_bundle import PAPERTRADE_HOLD_PROFILES
from custos.core.order_nonexecution import NativeDispatchAcknowledgement, NativeDispatchBinding
from custos.core.platform_process_fence import (
    PlatformPapertradeJournal,
    PlatformProcessLease,
    PlatformProcessRegistry,
)
from custos.core.platform_process_identity import (
    PlatformAccountAliases,
    PlatformFenceError,
    PlatformProcessContext,
    canonical_platform_bytes,
    papertrade_opening_account,
    signed_account_aliases,
)
from custos.core.runner_command_intake import VerifiedRunnerCommand
from custos.core.runner_fact import RunnerFactAuthority, RunnerStateStore
from custos.core.runtime_account_guard import HandoffAccountLease
from custos.core.runtime_authority import (
    RuntimeAccountIdentity,
    RuntimeAccountOccupied,
    RuntimeAuthorityError,
    RuntimeRiskPending,
    RuntimeStopEvidencePending,
)
from custos.core.runtime_handoff import SourceSessionWitness, SourceStopWitness
from custos.core.runtime_handoff_flat import (
    OPENING_OBSERVATION_MAX_AGE_SECONDS,
    HandoffFlatWitness,
    PapertradeOpeningObservation,
)
from custos.engines.nautilus.account_observation import (
    NativeAccountObservation,
    account_observation,
    native_account_stamp,
    require_account_progress,
)
from custos.engines.nautilus.local_host import (
    _require_direct_connection,
    papertrade_stop_cutoff,
    wait_for_native_stop,
)
from custos.engines.nautilus.local_reductions import (
    native_dispatch_binding,
    papertrade_position_size_matches,
    papertrade_reconciled_fill,
)
from custos.engines.nautilus.order_evidence import decode_document, journal_identity, order_evidence
from custos.engines.nautilus.production_handoff import _observe_chain, check_opening_observation
from custos.engines.nautilus.production_preflight import (
    _build_papertrade_account_node,
    _sessions,
    read_papertrade_observation,
)
from custos.engines.nautilus.runner_safety import NautilusCachedOrderSemantics
from custos.engines.nautilus.runtime_storage import NativeJournalProbe
from custos.engines.nautilus.strategy_run_declaration import declare_run
from custos.engines.nautilus.strategy_trading_scope import require_authorized_trading_scope
from custos.local.production_vault import session_address

if TYPE_CHECKING:
    from custos.core.runner_fact_producer import RunnerFactEventBridge

_ACCOUNT_ID = "PAPERTRADE-001"
_CLIENT_ID = "PAPERTRADE"
# Match the accepted Plan 43 production run's account freshness window.
_MAXIMUM_ACCOUNT_AGE = OPENING_OBSERVATION_MAX_AGE_SECONDS
_MAX_NATIVE_DEADLINE = (2**64 - 1) // 10**9
_log = get_logger("custos.papertrade_platform_opening")


@dataclass(frozen=True)
class _ExecutionWindow:
    risk_increase_until: int
    exit_until: int

    @classmethod
    def from_context(
        cls, context: PlatformProcessContext, *, for_stop: bool = False
    ) -> _ExecutionWindow:
        spec = context.spec
        configuration = spec["nautilus_config"]["venue"].get("execution_window")
        if not isinstance(configuration, dict) or set(configuration) != {
            "risk_increase_until",
            "exit_until",
        }:
            raise EngineDeploymentRefused(
                "papertrade_execution_window_invalid",
                "signed Papertrade execution window is missing or invalid",
            )
        risk = configuration["risk_increase_until"]
        exit_until = configuration["exit_until"]
        if (
            type(risk) is not int
            or type(exit_until) is not int
            or not 0 < risk <= exit_until <= _MAX_NATIVE_DEADLINE
        ):
            raise EngineDeploymentRefused(
                "papertrade_execution_window_invalid",
                "signed Papertrade execution window has invalid bounds",
            )
        policy = spec.get("shutdown_policy")
        confirmation = 30 if policy is None else policy["confirmation_timeout_secs"]
        result = cls(papertrade_stop_cutoff(risk, exit_until, confirmation), exit_until)
        if for_stop:
            result.require_exit_time()
        else:
            result.require_time()
        return result

    def require_time(self) -> None:
        if time.time() >= self.risk_increase_until:
            raise EngineDeploymentRefused(
                "papertrade_execution_window_invalid",
                "signed Papertrade execution window cannot preserve its exit reserve",
            )

    def require_exit_time(self) -> None:
        if time.time() >= self.exit_until:
            raise RuntimeAuthorityError("signed Papertrade exit window has elapsed")


_PreparedOpening = tuple[RuntimeAccountIdentity, Path, NativeJournalProbe, str, _ExecutionWindow]


class _NativeExecutionHold(Protocol):
    def release(self) -> None: ...


def _new_native_execution_hold() -> _NativeExecutionHold:
    try:
        from nautilus_trader.adapters.papertrade import PapertradeExecutionHold
    except ImportError as error:
        raise EngineDeploymentRefused(
            "papertrade_native_execution_hold_unavailable",
            "the selected Papertrade build has no Native execution hold",
        ) from error
    return PapertradeExecutionHold()


class _NativeRiskBlocker(Protocol):
    def require_account_observation(self) -> None: ...
    def set_observation_valid_until_ns(self, until_ns: int) -> None: ...
    def set_account_observation_valid_until_ns(self, digest: str, until_ns: int) -> None: ...
    def is_frozen(self) -> bool: ...
    def freeze(self) -> None: ...


def _new_native_risk_blocker() -> _NativeRiskBlocker:
    from nautilus_trader.adapters.papertrade import PapertradeRiskBlocker

    return PapertradeRiskBlocker()


def _build_native_node(
    account: RuntimeAccountIdentity,
    journal: PlatformPapertradeJournal,
    secret: str,
    leverage: int,
    window: _ExecutionWindow,
    *,
    execution_hold: _NativeExecutionHold | None = None,
    risk_blocker: _NativeRiskBlocker | None = None,
    dispatch_gate: Any = None,
):
    from custos_toolkit.contracts.engine_profile import ENGINE_PROFILE_ID
    from nautilus_trader.adapters.papertrade import PapertradeExecutionClientConfig
    from nautilus_trader.model import AccountId

    hold_options = {}
    if ENGINE_PROFILE_ID in PAPERTRADE_HOLD_PROFILES:
        hold_options["execution_hold"] = (
            _new_native_execution_hold() if execution_hold is None else execution_hold
        )
    if dispatch_gate is not None:
        hold_options["dispatch_gate"] = dispatch_gate
    blocker = _new_native_risk_blocker() if risk_blocker is None else risk_blocker
    blocker.require_account_observation()
    blocker.set_observation_valid_until_ns(0)
    config = PapertradeExecutionClientConfig(
        AccountId(_ACCOUNT_ID),
        account.wallet_address,
        str(journal.path),
        "custos-platform-papertrade-opening",
        session_private_key=secret,
        leverage=leverage,
        risk_increase_until=window.risk_increase_until,
        exit_until=window.exit_until,
        risk_blocker=blocker,
        **hold_options,
        **journal.native_open_args,
    )
    return _build_papertrade_account_node(config, "CUSTOS-PAPERTRADE-OPENING")


def _native_journal_probe(node):
    from nautilus_trader.model import ClientId

    return node.journal_identity_probe(ClientId(_CLIENT_ID), require_sole_execution_client=True)


def _read_journal_identity(
    probe: NativeJournalProbe, account: RuntimeAccountIdentity, journal: Path
) -> RuntimeStoreIdentity:
    try:
        return journal_identity(
            decode_document(probe.snapshot_json(), maximum_bytes=4096),
            owner=f"{account.chain_id}:{account.exchange}:{account.wallet_address}:{_ACCOUNT_ID}",
            path=journal,
        )
    except (ValueError, RuntimeError) as error:
        raise PlatformFenceError("platform_adapter_identity_differs") from error


class PapertradeTargetCredentialInvalid(ValueError):
    """The resolved local credential cannot represent this signed target."""


def _target_session_address(
    context: PlatformProcessContext, account: RuntimeAccountIdentity, credential: dict[str, object]
) -> str:
    wallet, secret = credential.get("api_key"), credential.get("api_secret")
    scope = context.spec.get("credential_scope")
    if (
        not isinstance(wallet, str)
        or wallet.lower() != account.wallet_address
        or not isinstance(secret, str)
        or not isinstance(scope, dict)
        or not isinstance(scope.get("scope_digest"), str)
        or credential.get("scope_digest") != scope["scope_digest"]
        or credential.get("permission_scope") != "trade_no_withdraw"
    ):
        raise PapertradeTargetCredentialInvalid("Papertrade target credential scope differs")
    try:
        return session_address(secret)
    except ValueError:
        raise PapertradeTargetCredentialInvalid(
            "Papertrade target session key is invalid"
        ) from None


def _papertrade_instrument_ids(spec: dict) -> tuple[str, ...]:
    from custos_toolkit_nautilus.adapter.utils import instrument_id_str

    try:
        instruments = tuple(instrument_id_str(pair, "papertrade") for pair in spec["pairs"])
    except ValueError as error:
        raise EngineDeploymentRefused(
            "papertrade_strategy_instrument_invalid",
            "signed Papertrade pairs must use native perpetual symbols",
        ) from error
    if len(instruments) != len(set(instruments)):
        raise EngineDeploymentRefused(
            "papertrade_strategy_instrument_invalid",
            "signed Papertrade pairs must be unique",
        )
    return instruments


def _require_papertrade_strategy(artifact: ActivatedEngineArtifactV1, spec: dict) -> object:
    from nautilus_trader.model import OmsType

    if not isinstance(artifact.activation_id, str) or not artifact.activation_id.strip():
        raise EngineDeploymentRefused(
            "strategy_activation_missing",
            "verified artifact activation identity is required",
        )
    strategy = artifact.create_strategy()
    require_authorized_trading_scope(strategy, spec, _papertrade_instrument_ids)
    # No state root: this lane gives a strategy no checkpoint directory yet.
    declare_run(
        strategy,
        instance_id=str(spec["deployment_instance_id"]),
        trading_mode=str(spec["trading_mode"]),
        state_root=None,
    )
    config = getattr(strategy, "config", None)
    trading = config.trading
    pairs = getattr(trading, "pairs", None)
    if (
        not isinstance(pairs, (list, tuple))
        or any(type(pair) is not str for pair in pairs)
        or sorted(pairs) != sorted(spec["pairs"])
        or type(trading.leverage) is not int
    ):
        raise EngineDeploymentRefused(
            "strategy_trading_scope_mismatch",
            "Papertrade strategy must declare the signed pairs and integer leverage",
        )
    oms_type = getattr(config, "oms_type", None)
    if type(oms_type) is not OmsType or oms_type != OmsType.HEDGING:
        raise EngineDeploymentRefused(
            "papertrade_strategy_position_routing_invalid",
            "Papertrade requires per-position HEDGING in the constructed strategy",
        )
    return strategy


def _registered_native_strategy_id(strategy: object) -> str:
    from nautilus_trader.trading import Strategy

    return str(Strategy.strategy_id.__get__(strategy, Strategy))


class PapertradeClosedOpening:
    """Keep the original lock through build, native proof and disposal."""

    def __init__(
        self,
        platform: PlatformProcessRegistry,
        store: RunnerStateStore,
        handoff: RuntimeAuthorityRegistry,
        authority: EngineLifecycleAuthority,
    ) -> None:
        self._platform = platform
        self._store = store
        self._handoff = handoff
        self._authority = authority
        self._account_lock: HandoffAccountLease | None = None
        self._lease: PlatformProcessLease | None = None
        self._node: Any = None
        self._execution_hold: _NativeExecutionHold | None = None
        self._execution_released = False
        self._stop_recovery = False
        self._risk_blocker: _NativeRiskBlocker | None = None
        self._last_risk_observation: NativeAccountObservation | None = None
        self._strategy: Any = None
        self._stop_cancellations: set[str] = set()
        self._stop_closes: set[str] = set()
        self._prepared: _PreparedOpening | None = None
        self._handle: Any = None
        self._running: asyncio.Task | None = None
        self._stop_requested = False
        self._native_send_gate: Any = None
        self._native_stop_authority: VerifiedRunnerCommand | None = None
        self._witnessed_stop: tuple[VerifiedRunnerCommand, SourceStopWitness] | None = None
        self._observation_lock = asyncio.Lock()
        self._last_opening_flat: HandoffFlatWitness | None = None

    def prepare(
        self,
        credential: dict[str, object],
        *,
        artifact: ActivatedEngineArtifactV1,
        retain_execution_hold: bool = False,
    ) -> tuple[Any, object, PlatformProcessLease, PlatformProcessContext]:
        from custos_toolkit.contracts.engine_profile import ENGINE_PROFILE_ID

        if retain_execution_hold and ENGINE_PROFILE_ID not in PAPERTRADE_HOLD_PROFILES:
            raise RuntimeAuthorityError("Papertrade strategy startup requires the Native hold")
        if self._account_lock is not None:
            raise PlatformFenceError("platform_owner_still_held")
        context = self._store.platform_process_snapshot(self._authority).context
        try:
            account = papertrade_opening_account(context)
            with self._handoff.account_guard(account, require_registered=True) as guard:
                if self._store.platform_process_snapshot(self._authority).context != context:
                    raise PlatformFenceError("platform_desired_stale")
                self._account_lock = guard.claim_platform_handoff_opening(context)
        except RuntimeAccountOccupied as error:
            raise PlatformFenceError("platform_account_occupied") from error
        except (OSError, RuntimeAuthorityError) as error:
            raise PlatformFenceError("platform_handoff_account_unavailable") from error

        try:
            target_session = _target_session_address(context, account, credential)
            source = self._handoff.read_handoff_source(account)
            if any(witness.session_address == target_session for witness in source.sessions):
                raise PapertradeTargetCredentialInvalid(
                    "Papertrade target session was used by the source"
                )
            window = _ExecutionWindow.from_context(context)
            strategy = _require_papertrade_strategy(artifact, context.spec)
            hold_options = {}
            if retain_execution_hold:
                self._execution_hold = _new_native_execution_hold()
                hold_options["execution_hold"] = self._execution_hold
                self._risk_blocker = _new_native_risk_blocker()
                hold_options["risk_blocker"] = self._risk_blocker
                self._add_native_send_gate(hold_options)
            journal = self._platform.prepare_papertrade_journal(
                self._store, context, self._account_lock, target_session
            )
            self._node = _build_native_node(
                account,
                journal,
                cast(str, credential["api_secret"]),
                context.spec["leverage"],
                window,
                **hold_options,
            )
            probe = _native_journal_probe(self._node)
            observed = _read_journal_identity(probe, account, journal.path)
            native_account = PlatformAccountAliases._from_native_resolution(
                context, signed_account_aliases(context), canonical_platform_bytes(asdict(account))
            )
            self._lease = self._platform.claim_closed(
                self._store, native_account, held_handoff=self._account_lock
            )
            self._lease.bind_papertrade_journal(journal, observed)
            self._prepared = account, journal.path, probe, target_session, window
            return self._node, strategy, self._lease, context
        except BaseException:
            self.close()
            raise

    def prepare_stop_recovery(
        self,
        verified: VerifiedRunnerCommand,
        context: PlatformProcessContext,
        credential: dict[str, object],
    ) -> tuple[Any, Any, PlatformProcessLease]:
        """Reopen the registered journal with a frozen Native execution client."""
        from custos_toolkit.contracts.engine_profile import ENGINE_PROFILE_ID
        from nautilus_trader.model import InstrumentId, OmsType, StrategyId
        from nautilus_trader.trading import Strategy, StrategyConfig

        if (
            self._node is not None
            or self._lease is not None
            or self._account_lock is not None
            or self._stop_requested
            or context.authority != self._authority
            or ENGINE_PROFILE_ID not in PAPERTRADE_HOLD_PROFILES
        ):
            raise RuntimeAuthorityError("Papertrade STOP recovery requires a new held Native node")
        _require_direct_connection()
        window = _ExecutionWindow.from_context(context, for_stop=True)
        account = papertrade_opening_account(context)
        target_session = _target_session_address(context, account, credential)
        instruments = [
            InstrumentId.from_str(value) for value in _papertrade_instrument_ids(context.spec)
        ]

        class RecoveryStrategy(Strategy):
            """Own the execution callbacks without running strategy signals."""

        try:
            self._lease, journal = self._platform.claim_papertrade_stop_recovery(
                self._store,
                verified,
                handoff_registry=self._handoff,
                session_address=target_session,
            )
            self._execution_hold = _new_native_execution_hold()
            self._risk_blocker = _new_native_risk_blocker()
            self._risk_blocker.freeze()
            hold_options = {
                "execution_hold": self._execution_hold,
                "risk_blocker": self._risk_blocker,
            }
            self._add_native_send_gate(hold_options)
            self._node = _build_native_node(
                account,
                journal,
                cast(str, credential["api_secret"]),
                context.spec["leverage"],
                window,
                **hold_options,
            )
            probe = _native_journal_probe(self._node)
            observed = _read_journal_identity(probe, account, journal.path)
            self._lease.checkpoint_papertrade_journal(observed)
            self._prepared = account, journal.path, probe, target_session, window
            native_id = (
                StrategyId(journal.native_strategy_id)
                if journal.native_strategy_id is not None
                else None
            )
            self._strategy = RecoveryStrategy(
                StrategyConfig(
                    strategy_id=native_id,
                    order_id_tag="STOP" if native_id is None else None,
                    oms_type=OmsType.HEDGING,
                    use_uuid_client_order_ids=True,
                    use_hyphens_in_client_order_ids=False,
                    external_order_instrument_ids=instruments,
                )
            )
            self._stop_recovery = True
            self._native_stop_authority = verified
            return self._node, self._strategy, self._lease
        except BaseException:
            self.close()
            raise

    def _add_native_send_gate(self, options: dict[str, Any]) -> None:
        from custos_toolkit.contracts.engine_profile import ENGINE_VERSION

        if ENGINE_VERSION != "2.0.0rc5+papertrade.10":
            return
        try:
            from nautilus_trader.adapters.papertrade import PapertradeDispatchGate
        except ImportError as error:
            raise EngineDeploymentRefused(
                "papertrade_native_send_confirmation_unavailable",
                "the selected Papertrade build has no Native send confirmation",
            ) from error
        self._native_send_gate = PapertradeDispatchGate(self._acknowledge_native_send)
        options["dispatch_gate"] = self._native_send_gate

    @property
    def uses_native_send_confirmation(self) -> bool:
        return self._native_send_gate is not None

    def _native_send_evidence(self, identifier: str, raw: str | None = None):
        if self._prepared is None or self._lease is None:
            raise RuntimeAuthorityError("Papertrade Native send has no held journal")
        account, path, probe, _, _ = self._prepared
        owner = f"{account.chain_id}:{account.exchange}:{account.wallet_address}:{_ACCOUNT_ID}"
        return order_evidence(
            probe.order_evidence_json(identifier) if raw is None else raw,
            owner=owner,
            path=path,
            account_id=_ACCOUNT_ID,
            client_id=_CLIENT_ID,
            client_order_id=identifier,
        )

    def capture_native_send(
        self, order, position_id, params
    ) -> tuple[NativeDispatchBinding, RuntimeStoreIdentity]:
        from nautilus_trader.adapters.papertrade import PapertradeExecutionClientFactory

        if not self.uses_native_send_confirmation:
            raise RuntimeAuthorityError("Papertrade Native send is not configured")
        identifier = str(order.client_order_id)
        observed = self._native_send_evidence(identifier)
        if observed.kind != "missing":
            raise RuntimeAuthorityError("Papertrade already used the client order ID")
        declared = None if params is None else params.get("papertrade_position_id")
        routed = None if position_id is None else str(position_id).removeprefix("PT-")
        if declared is not None and (
            type(declared) is not str or (routed is not None and declared != routed)
        ):
            raise RuntimeAuthorityError("Papertrade Native send position routes differ")
        target = routed if declared is None else declared
        return NativeDispatchBinding(
            client_order_id=identifier,
            native_account_id=_ACCOUNT_ID,
            client_id=_CLIENT_ID,
            instrument_id=str(order.instrument_id),
            side=cast(Literal["BUY", "SELL"], str(order.side)),
            quantity=order.quantity.as_decimal(),
            quote_quantity=order.is_quote_quantity,
            reduce_only=order.is_reduce_only,
            target=target,
            submission_params_keccak256=PapertradeExecutionClientFactory().submission_params_keccak256(
                params
            ),
        ), observed.journal

    def _acknowledge_native_send(self, raw: str) -> bool:
        from custos.core.opening_release_state import require_permission

        try:
            lease = self._lease
            if lease is None or not self._execution_released:
                return False
            identifier = decode_document(raw, maximum_bytes=16384).get("client_order_id")
            if type(identifier) is not str:
                return False
            observed = self._native_send_evidence(identifier, raw)
            current = self._native_send_evidence(identifier)
            native = observed.binding
            if (
                observed.kind != "unproven"
                or current.kind != "unproven"
                or native is None
                or current.binding != native
                or current.journal.store_id != observed.journal.store_id
                or current.journal.sequence < observed.journal.sequence
                or native.action != ("closePositions" if native.reduce_only else "openPosition")
            ):
                return False
            evidence = NativeDispatchAcknowledgement(
                native_dispatch_binding(observed, native),
                observed.journal.store_id,
                observed.journal.sequence,
                native.intent_id,
                native.command_keccak256,
                native.deadline,
            )
            stop = self._native_stop_authority
            if stop is not None:
                if not native.reduce_only:
                    return False
                with lease.papertrade_stop_action(stop):
                    self._store.acknowledge_papertrade_native_send_sync(lease, evidence)
                lease.checkpoint_papertrade_stop(stop)
            else:
                with (
                    self._store.opening_control_action(self._authority) as connection,
                    lease.dispatch_control(connection),
                ):
                    if not native.reduce_only and (
                        self._stop_requested
                        or self._risk_blocker is None
                        or self._risk_blocker.is_frozen()
                    ):
                        return False
                    require_permission(self._store._identity, connection, self._authority, lease)
                    self._store.acknowledge_papertrade_native_send_sync(lease, evidence)
                lease.checkpoint()
            return True
        except Exception as error:
            if self._risk_blocker is not None:
                self._risk_blocker.freeze()
            _log.warning("platform_papertrade_native_ack_failed", error_type=type(error).__name__)
            return False

    def start_stop_recovery(self, verified: VerifiedRunnerCommand) -> asyncio.Task:
        """Run reconciliation and allow only the exits gated by this STOP."""
        if (
            not self._stop_recovery
            or self._prepared is None
            or self._lease is None
            or self._execution_hold is None
            or self._risk_blocker is None
            or not self._risk_blocker.is_frozen()
            or self._running is not None
            or self._stop_requested
        ):
            raise RuntimeAuthorityError("Papertrade STOP recovery is not prepared")
        self._node.add_strategy(self._strategy)
        expected_strategy = self._lease.papertrade_native_strategy_id
        if (
            expected_strategy is not None
            and _registered_native_strategy_id(self._strategy) != expected_strategy
        ):
            raise PlatformFenceError("platform_storage_binding_differs")
        self._handle = self._node.handle()
        with self._lease.papertrade_stop_action(verified):
            self._prepared[-1].require_exit_time()
            self._execution_hold.release()
            self._execution_released = True
            self._running = asyncio.create_task(self._node.run_async())
        return self._running

    @property
    def execution_released(self) -> bool:
        return self._execution_released

    def _release_execution_hold(self, lease: PlatformProcessLease, task: asyncio.Task) -> None:
        if (
            self._lease is not lease
            or self._prepared is None
            or self._running is not task
            or task.done()
            or self._stop_requested
            or self._observation_lock.locked()
            or self._stop_recovery
            or self._execution_hold is None
            or self._execution_released
        ):
            raise RuntimeAuthorityError(
                "Papertrade release requires its original held running node"
            )
        self._prepared[-1].require_time()
        self._execution_hold.release()
        self._execution_released = True

    def request_stop(self) -> None:
        self._stop_requested = True
        self.freeze_risk_increase()
        if self._running is not None and not self._running.done():
            self._handle.stop()

    def freeze_risk_increase(self) -> None:
        if self._risk_blocker is not None:
            self._risk_blocker.freeze()

    async def wait_for_stop(self) -> None:
        if self._running is not None:
            await wait_for_native_stop(self._running, lambda _: None)

    @property
    def running_task(self) -> asyncio.Task:
        if self._running is None or self._running.done() or self._execution_hold is None:
            raise RuntimeAuthorityError("Papertrade has no running node with a retained hold")
        return self._running

    def mount(self, strategy: object) -> None:
        if (
            self._node is None
            or self._lease is None
            or self._execution_hold is None
            or self._running is not None
            or self._stop_requested
            or self._stop_recovery
        ):
            raise RuntimeAuthorityError("Papertrade strategy mount requires its current held node")
        self._lease.assert_current()
        self._node.add_strategy(strategy)
        self._lease.bind_papertrade_native_strategy(_registered_native_strategy_id(strategy))
        self._strategy = strategy

    def _read_account(self) -> NativeAccountObservation:
        account, journal, probe, _, _ = self._prepared
        return account_observation(
            probe.account_observation_json(),
            owner=f"{account.chain_id}:{account.exchange}:{account.wallet_address}:{_ACCOUNT_ID}",
            path=journal,
            account_id=_ACCOUNT_ID,
            client_id=_CLIENT_ID,
        )

    def _account_source_ready(self, source: NativeAccountObservation) -> bool:
        _, _, _, target_session, window = self._prepared
        return (
            source.account_source_healthy
            and source.reconciliation_complete
            and source.trading_covered_block >= source.source_block
            and source.session_key_address == target_session
            and source.session_key_expiry_raw is not None
            and source.session_key_expiry_raw > window.exit_until
        )

    def _stop_observation(self):
        source = self._read_account()
        if not self._account_source_ready(source) or not (
            0 <= time.time() - source.source_timestamp <= _MAXIMUM_ACCOUNT_AGE
        ):
            raise RuntimeAuthorityError("Papertrade STOP awaits a fresh reconciled account")
        self._lease.checkpoint_papertrade_journal(source.journal)
        return source

    def require_fresh_risk_observation(self, policy_id: UUID, arm: bool, *, cache) -> None:
        """Bind the current account digest to a signed risk-increasing dispatch."""
        from custos.engines.nautilus.local_risk_cache import cache_risk_frame

        blocker = self._risk_blocker
        if (
            blocker is None
            or not self._execution_released
            or self._stop_requested
            or self._running is None
            or self._running.done()
            or blocker.is_frozen()
        ):
            raise RuntimeRiskPending("Papertrade Native risk increase is closed")
        blocker.set_observation_valid_until_ns(0)
        try:
            source = self._read_account()
            self._lease.require_papertrade_journal(source.journal)
            frame = cache_risk_frame(cache, account_id=_ACCOUNT_ID, instrument_ids=())
            if not self._account_source_ready(source) or any(
                (
                    source.pending_client_order_ids,
                    source.venue_operation_intent_ids,
                    source.queued_raw,
                    source.queue_node_count,
                    source.consumable_debt_raw,
                )
            ):
                raise RuntimeRiskPending("Papertrade has no resolved Native account observation")
            if frame.account_stamp != native_account_stamp(
                source
            ) or not self._risk_positions_match(source, frame.positions, cache):
                raise RuntimeRiskPending("Papertrade cache and Native account do not agree")
            previous = self._last_risk_observation
            if previous is not None:
                if source.journal.sequence < previous.journal.sequence:
                    raise RuntimeRiskPending("Papertrade Native journal regressed")
                require_account_progress(previous, source)
        except RuntimeRiskPending:
            raise
        except (OSError, ValueError, RuntimeError) as error:
            raise RuntimeRiskPending(
                "Papertrade Native account observation is unavailable"
            ) from error
        policy_until = self._store.papertrade_risk_policy_deadline_ns(
            self._authority,
            policy_id,
            {
                position.position_id: (
                    position.instrument_id,
                    "buy" if position.is_long else "sell",
                    position.quantity,
                )
                for position in frame.positions
            },
        )
        observed_ns = source.source_timestamp * 10**9
        until_ns = min(
            observed_ns + _MAXIMUM_ACCOUNT_AGE * 10**9,
            policy_until,
            self.risk_increase_until * 10**9,
        )
        if not observed_ns <= time.time_ns() < until_ns:
            raise RuntimeRiskPending("Papertrade Native account observation is stale")
        if arm:
            blocker.set_account_observation_valid_until_ns(
                source.account_snapshot_keccak256, until_ns
            )
            self._last_risk_observation = source

    @staticmethod
    def _risk_positions_match(source: NativeAccountObservation, rows, cache) -> bool:
        from nautilus_trader.model import InstrumentId

        positions = {row.position_id: row for row in rows}
        if set(positions) != {row.position_id for row in source.positions}:
            return False
        for row in source.positions:
            position = positions[row.position_id]
            if (
                row.use_debt
                or position.instrument_id != row.instrument_id
                or position.is_long != row.is_long
                or not papertrade_position_size_matches(
                    row,
                    position.quantity,
                    cache.instrument(InstrumentId.from_str(row.instrument_id)),
                )
            ):
                return False
        return True

    @staticmethod
    def _stop_is_flat(source, positions, orders) -> bool:
        return not any(
            (
                source.positions,
                positions,
                orders,
                source.pending_client_order_ids,
                source.venue_operation_intent_ids,
                source.locked_raw,
                source.queued_raw,
                source.queue_node_count,
                source.consumable_debt_raw,
            )
        )

    def require_flat_stop(self, *, cache) -> None:
        """Without a signed STOP, the released process can only retire when flat."""
        from nautilus_trader.model import AccountId

        self._lease.assert_current()
        if self._risk_blocker is None:
            raise RuntimeAuthorityError("Papertrade STOP lacks its original Native risk blocker")
        self._risk_blocker.freeze()
        account_id = AccountId(_ACCOUNT_ID)
        source = self._stop_observation()
        if not self._stop_is_flat(
            source,
            cache.positions_open(account_id=account_id),
            self._stop_orders(cache, account_id),
        ):
            raise RuntimeAuthorityError("a nonflat Papertrade node requires its signed STOP")

    async def drain_signed_stop(
        self,
        verified,
        *,
        cache,
        timeout_secs: float,
        flatten: bool,
        record_order_event: Callable[[Any], None] | None = None,
        fact_bridge: RunnerFactEventBridge | None = None,
    ) -> None:
        """Drain only the original account. Preserve its lease on an unproved exit."""
        from nautilus_trader.model import AccountId, ClientId
        from nautilus_trader.trading import Strategy

        if not self._execution_released or self._strategy is None or self._risk_blocker is None:
            raise RuntimeAuthorityError("Papertrade STOP has no released original Native node")
        if self._stop_recovery and (record_order_event is None or fact_bridge is None):
            raise RuntimeAuthorityError(
                "Papertrade STOP recovery requires its original risk ledger and signed fill bridge"
            )
        with self._lease.papertrade_stop_action(verified):
            self._risk_blocker.freeze()
            self._native_stop_authority = verified
            self._witnessed_stop = None
        task = self.running_task
        account_id = AccountId(_ACCOUNT_ID)
        client_id = ClientId(_CLIENT_ID)
        window = self._prepared[-1]
        leverage = verified.command.to_runtime_spec().leverage if self._stop_recovery else None
        deadline = time.monotonic() + min(timeout_secs, window.exit_until - time.time())
        while not task.done() and time.monotonic() < deadline:
            try:
                source = self._stop_observation()
            except (ValueError, RuntimeError):
                await asyncio.sleep(0.2)
                continue
            with self._lease.papertrade_stop_action(verified):
                if (
                    task.done()
                    or time.monotonic() >= deadline
                    or time.time() >= window.exit_until
                    or not 0 <= time.time() - source.source_timestamp <= _MAXIMUM_ACCOUNT_AGE
                ):
                    break
                positions = list(cache.positions_open(account_id=account_id))
                orders = self._stop_orders(cache, account_id)
                pending = ()
                pending_facts = ()
                closable = None
                if self._stop_recovery:
                    instance = self._authority.deployment_instance_id
                    pending = self._store.unsettled_order_reservations_sync(instance)
                    pending_facts = self._store.pending_recovered_opening_facts_sync(instance)
                    self._flush_recovered_opening_facts(instance, pending_facts, fact_bridge)
                    # A settlement made below must commit before that position can
                    # close. Unknown reservations must not block other booked lots.
                    closable = {
                        str(position.id)
                        for position in positions
                        if self._store.papertrade_stop_position_is_booked_sync(
                            instance,
                            position_id=str(position.id),
                            instrument_id=str(position.instrument_id),
                            side="buy" if position.is_long else "sell",
                            quantity=position.quantity.as_decimal(),
                        )
                    }
                    if pending or closable:
                        uncommitted = self._reconcile_recovered_openings(
                            source,
                            cache,
                            pending,
                            booked_opening_ids={
                                str(position.opening_order_id)
                                for position in positions
                                if str(position.id) in closable
                            },
                            queued_event_ids={facts[0]["event_id"] for facts in pending_facts},
                            record_order_event=record_order_event,
                            fact_bridge=fact_bridge,
                            leverage=leverage,
                        )
                        closable.difference_update(uncommitted)
                if (
                    not pending
                    and not pending_facts
                    and self._stop_is_flat(source, positions, orders)
                ):
                    self._witnessed_stop = (
                        verified,
                        SourceStopWitness(
                            checkpoint=SourceSessionWitness(
                                session_address=self._prepared[3],
                                journal_id=source.journal.store_id,
                                checkpoint_revision=source.checkpoint_revision,
                                account_snapshot_keccak256=source.account_snapshot_keccak256,
                                source_block=source.source_block,
                                source_timestamp=source.source_timestamp,
                            ),
                            trading_covered_block=source.trading_covered_block,
                        ),
                    )
                    return
                if (source.positions or positions) and not flatten:
                    raise RuntimeAuthorityError("signed Papertrade STOP lacks a flatten policy")
                for order in orders:
                    key = str(order.client_order_id)
                    if (
                        order.is_reduce_only is False
                        and key in source.pending_client_order_ids
                        and key not in self._stop_cancellations
                    ):
                        # Single-order cancel is bound to ordinary running control.
                        # Send only this journal-owned opening through the typed batch
                        # port under the current signed STOP and original lease.
                        Strategy.cancel_orders(
                            self._strategy, [order.client_order_id], client_id=client_id
                        )
                        self._stop_cancellations.add(key)
                if (
                    not orders
                    and not source.pending_client_order_ids
                    and not source.venue_operation_intent_ids
                ):
                    self._close_reconciled_positions(
                        source, positions, cache, client_id, closable=closable
                    )
            await asyncio.sleep(0.2)
        if (
            (self._stop_recovery or self._stop_cancellations)
            and not task.done()
            and time.time() < window.exit_until
        ):
            raise RuntimeStopEvidencePending(window.exit_until)
        raise RuntimeAuthorityError("signed Papertrade STOP could not confirm a flat account")

    def _reconcile_recovered_openings(
        self,
        source,
        cache,
        pending,
        *,
        booked_opening_ids,
        queued_event_ids,
        record_order_event,
        fact_bridge,
        leverage,
    ) -> set[str]:
        """Settle pending pre-crash openings under the signed STOP's SQLite writer."""
        from nautilus_trader.model import ClientOrderId

        instance = self._authority.deployment_instance_id
        account, path, probe, _, _ = self._prepared
        semantics = NautilusCachedOrderSemantics(cache)
        pending_ids = {reservation.client_order_id for reservation in pending}
        uncommitted = set()
        for key in sorted(pending_ids | booked_opening_ids):
            if key not in pending_ids and not self._store.has_order_reservation_sync(instance, key):
                continue
            try:
                observed = order_evidence(
                    probe.order_evidence_json(key),
                    owner=f"{account.chain_id}:{account.exchange}:{account.wallet_address}:{_ACCOUNT_ID}",
                    path=path,
                    account_id=_ACCOUNT_ID,
                    client_id=_CLIENT_ID,
                    client_order_id=key,
                )
            except (ValueError, RuntimeError):
                continue
            self._lease.require_papertrade_journal(observed.journal)
            binding = observed.binding
            if observed.kind != "missing" and (
                binding is None or binding.action != "openPosition" or binding.reduce_only
            ):
                continue
            current = self._read_account()
            if (
                not self._account_source_ready(current)
                or current.account_snapshot_keccak256 != source.account_snapshot_keccak256
                or not 0 <= time.time() - current.source_timestamp <= _MAXIMUM_ACCOUNT_AGE
            ):
                return uncommitted
            if observed.kind == "missing":
                if (
                    key in pending_ids
                    and key not in current.pending_client_order_ids
                    and semantics.cached_order(ClientOrderId(key)) is None
                ):
                    self._store.release_unsent_papertrade_opening_sync(
                        self._lease, key, observed.journal
                    )
                continue
            if (
                key in pending_ids
                and observed.kind == "proven_no_fill"
                and (
                    key not in current.pending_client_order_ids
                    and binding.intent_id not in current.venue_operation_intent_ids
                    and all(p.opening_intent_id != binding.intent_id for p in current.positions)
                )
            ):
                self._store.release_order_reservation_sync(
                    event_id=f"papertrade-stop-no-fill:{instance}:{observed.journal.store_id}:{binding.command_keccak256}",
                    deployment_instance_id=instance,
                    client_order_id=key,
                    reason="canceled",
                )
            elif observed.kind == "filled":
                event = papertrade_reconciled_fill(observed, current, semantics, leverage=leverage)
                if (
                    event is not None
                    and str(event.strategy_id) == self._lease.papertrade_native_strategy_id
                ):
                    facts = fact_bridge.recovered_opening_facts(event)
                    if facts[0]["event_id"] in queued_event_ids:
                        continue
                    try:
                        with self._store._outbox.scoped_connection(instance=instance, write=True):
                            if key in pending_ids:
                                record_order_event(event)
                            booked = self._store.load_order_reservation_sync(instance, key)
                            if (
                                booked.reserved_notional
                                or booked.filled_exposure <= 0
                                or booked.filled_quantity != event.last_qty.as_decimal()
                            ):
                                raise RuntimeAuthorityError(
                                    "recovered opening fill differs from its booked lot"
                                )
                            fact_bridge.emit_recovered_opening_facts(facts)
                    except Exception as error:
                        if key not in pending_ids:
                            self._store.remember_recovered_opening_facts_sync(instance, facts)
                            # Only allow the position to close once its obligation
                            # survives the STOP writer committing.
                            uncommitted.add(str(event.position_id))
                        _log.warning(
                            "papertrade_recovered_opening_fill_write_failed",
                            deployment_instance_id=str(instance),
                            client_order_id=key,
                            error_type=type(error).__name__,
                        )
        return uncommitted

    def _flush_recovered_opening_facts(self, instance, groups, fact_bridge) -> None:
        for facts in groups:
            try:
                with self._store._outbox.scoped_connection(instance=instance, write=True):
                    fact_bridge.emit_recovered_opening_facts(facts)
                    self._store.complete_recovered_opening_facts_sync(fact_bridge.authority, facts)
            except Exception as error:
                _log.warning(
                    "papertrade_recovered_opening_fact_retry_failed",
                    deployment_instance_id=str(instance),
                    event_id=facts[0]["event_id"],
                    error_type=type(error).__name__,
                )

    @staticmethod
    def _stop_orders(cache, account_id):
        return tuple(
            {
                order.client_order_id: order
                for order in (
                    *cache.orders_open(account_id=account_id),
                    *cache.orders_inflight(account_id=account_id),
                )
            }.values()
        )

    def _close_reconciled_positions(
        self, source, positions, cache, client_id, *, closable=None
    ) -> None:
        from nautilus_trader.model import OrderSide, TimeInForce
        from nautilus_trader.trading import Strategy

        truth = {position.position_id: position for position in source.positions}
        cached = {str(position.id): position for position in positions}
        if set(truth) != set(cached) or len(cached) != len(positions):
            return
        for key, position in cached.items():
            observed = truth[key]
            if (
                key in self._stop_closes
                or (closable is not None and key not in closable)
                or observed.is_long != position.is_long
                or observed.instrument_id != str(position.instrument_id)
                or not papertrade_position_size_matches(
                    observed,
                    position.quantity.as_decimal(),
                    cache.instrument(position.instrument_id),
                )
            ):
                continue
            close = self._strategy.order_factory.market(
                instrument_id=position.instrument_id,
                order_side=OrderSide.SELL if position.is_long else OrderSide.BUY,
                quantity=position.quantity,
                time_in_force=TimeInForce.GTC,
                reduce_only=True,
            )
            if not close.is_reduce_only:
                raise RuntimeAuthorityError("Papertrade STOP requires a Native reduce-only order")
            if self.uses_native_send_confirmation:
                binding, observed_journal = self.capture_native_send(close, position.id, None)
                self._store.arm_papertrade_native_close_sync(self._lease, binding, observed_journal)
            self._stop_closes.add(key)
            Strategy.submit_order(
                self._strategy, close, position_id=position.id, client_id=client_id
            )

    async def observe(self, *, keep_running: bool = False) -> PapertradeOpeningObservation:
        """Read current flat and old-session evidence on the same held Native node."""
        from custos_toolkit.contracts.engine_profile import ENGINE_PROFILE_ID

        if keep_running and ENGINE_PROFILE_ID not in PAPERTRADE_HOLD_PROFILES:
            raise RuntimeAuthorityError(
                "continuing Papertrade observation requires the Native hold"
            )
        async with self._observation_lock:
            lease, prepared, running = self._lease, self._prepared, self._running
            if (
                lease is None
                or prepared is None
                or self._execution_released
                or (running is not None and (not keep_running or running.done()))
            ):
                raise RuntimeAuthorityError(
                    "Papertrade opening observation requires a prepared node"
                )
            succeeded = False
            try:
                observation, journal = await self._capture_opening(lease, prepared)
                if keep_running:
                    if self._running is None or self._running.done():
                        raise RuntimeAuthorityError(
                            "Papertrade opening node stopped during capture"
                        )
                    self._record_opening_snapshot(lease, prepared[-1], observation, journal)
                succeeded = True
            finally:
                if not keep_running or not succeeded:
                    if self._running is not None and not self._running.done():
                        self._handle.stop()
                    await self.wait_for_stop()
            if not keep_running:
                self._record_opening_snapshot(lease, prepared[-1], observation, journal)
            return observation

    async def cash_inventory(
        self, authority: RunnerFactAuthority, runtime_artifact_digest: str
    ) -> dict[str, Any]:
        from custos.core.opening_inventory_contract import papertrade_cash_inventory

        prepared = self._prepared
        running = self.running_task
        if prepared is None:
            raise RuntimeAuthorityError("Papertrade cash inventory requires its held running node")
        proof = await self.observe(keep_running=True)
        if self.running_task is not running or self._prepared is not prepared:
            raise RuntimeAuthorityError("Papertrade cash inventory lost its original node")
        return papertrade_cash_inventory(authority, prepared[0], proof, runtime_artifact_digest)

    @property
    def risk_increase_until(self) -> int:
        if self._prepared is None or self._execution_hold is None:
            raise RuntimeAuthorityError("Papertrade lacks a retained signed execution window")
        return self._prepared[-1].risk_increase_until

    async def _capture_opening(
        self, lease: PlatformProcessLease, prepared: _PreparedOpening
    ) -> tuple[PapertradeOpeningObservation, RuntimeStoreIdentity]:
        _require_direct_connection()
        account, journal, probe, target_session, window = prepared
        lease.assert_current()
        source = self._handoff.read_handoff_source(account)
        committed = self._handoff.read_handoff_commit(account, expected_source=source)
        if committed is None:
            raise RuntimeAuthorityError("Papertrade opening requires the committed boundary")
        chain = await _observe_chain(
            account,
            source,
            committed.flat.finalized_block,
            committed.flat.finalized_timestamp,
            _MAXIMUM_ACCOUNT_AGE,
            target_session=target_session,
        )
        if not chain.old_sessions_absent:
            raise RuntimeAuthorityError("Papertrade opening found a previous session on chain")
        session_expiry = chain.target_session_expiry
        if session_expiry is None or session_expiry <= window.exit_until:
            raise RuntimeAuthorityError(
                "Papertrade target session does not cover the signed exit deadline"
            )
        lease.assert_current()
        if self._stop_requested:
            raise RuntimeAuthorityError("Papertrade opening was stopped before observation")
        window.require_time()

        if self._running is None:
            self._handle = self._node.handle()
            self._running = asyncio.create_task(self._node.run_async())
        native, public = await read_papertrade_observation(
            probe,
            self._running,
            account,
            journal,
            _MAXIMUM_ACCOUNT_AGE,
            expected_session=target_session,
        )
        observation = check_opening_observation(
            source,
            committed.flat,
            native,
            public,
            chain,
            maximum_age=_MAXIMUM_ACCOUNT_AGE,
            expected_session=target_session,
        )
        if (
            native.session_key_expiry_raw != session_expiry
            or _sessions(public).get(target_session) != session_expiry
        ):
            raise RuntimeAuthorityError("Papertrade target session registration differs from chain")
        return observation, native.journal

    def _record_opening_snapshot(
        self,
        lease: PlatformProcessLease,
        window: _ExecutionWindow,
        observation: PapertradeOpeningObservation,
        journal: RuntimeStoreIdentity,
    ) -> None:
        if self._stop_requested:
            raise RuntimeAuthorityError("Papertrade opening was stopped during observation")
        if self._last_opening_flat is not None:
            observation.flat.require_not_behind(self._last_opening_flat)
        lease.checkpoint_papertrade_journal(journal)
        lease.assert_current()
        if self._stop_requested:
            raise RuntimeAuthorityError("Papertrade opening was stopped during observation")
        now = time.time()
        observation.flat.require_fresh(now=now, maximum_age=_MAXIMUM_ACCOUNT_AGE)
        window.require_time()
        self._last_opening_flat = observation.flat

    def close(self) -> None:
        if self._running is not None and not self._running.done():
            raise RuntimeAuthorityError("Papertrade observation cannot be disposed while running")
        if self._node is not None:
            if self._lease is not None and self._prepared is not None:
                account, journal, probe, _, _ = self._prepared
                self._lease.checkpoint_papertrade_journal(
                    _read_journal_identity(probe, account, journal)
                )
            self._node.dispose()
            self._node = None
        if self._lease is not None:
            if (
                self._witnessed_stop is not None
                and self._stop_requested
                and self._running is not None
                and not self._running.cancelled()
                and self._running.exception() is None
            ):
                self._lease.close(witnessed_stop=self._witnessed_stop)
            else:
                self._lease.close()
            self._lease = None
        elif self._account_lock is not None:
            self._account_lock.close()
        self._handle = None
        self._prepared = None
        self._running = None
        self._execution_hold = None
        self._native_send_gate = None
        self._native_stop_authority = None
        self._witnessed_stop = None
        self._last_opening_flat = None
        self._account_lock = None
