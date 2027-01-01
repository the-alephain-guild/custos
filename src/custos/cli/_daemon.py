"""Post-parse daemon runtime — reconciler + snapshot publisher + heartbeat.

Extracted from the legacy flat CLI ``_run`` coroutine so both the
``arx-runner start`` subcommand and any future embedding call site can
enter the runtime by handing in a compatible ``argparse.Namespace``.

Startup verifies the age-encrypted machine principal against Crucible
authority before connecting NATS.  Missing, expired, revoked, or mismatched
authority therefore cannot leave a stale ready file or start execution.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import hashlib
import logging
import os
import signal
import sys
import time
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from custos.artifacts.development_runtime import (
    DevelopmentArtifactRuntimeConfigV1,
    DevelopmentStrategyArtifactRuntimeV1,
)
from custos.artifacts.immutable_material import (
    HttpOciBlobTransportV1,
    RegistryPullCredentialV1,
    RegistryStrategyReleaseMaterializerV1,
)
from custos.artifacts.policy import ArchiveLimitsV1
from custos.artifacts.release_resolver import (
    CrucibleStrategyReleaseArtifactResolverV1,
    StrategyReleaseArtifactResolverV1,
    UnavailableStrategyReleaseArtifactResolverV1,
)
from custos.artifacts.runtime import (
    ArtifactRuntimeCapabilityV1,
    ArtifactRuntimeConfigV1,
    StrategyArtifactRuntimeV1,
)
from custos.artifacts.sigstore_verifier import ProductionSigstoreVerifier
from custos.artifacts.verification_types import RunnerLocalArtifactVerificationConfig
from custos.contracts.crucible_runner_safety_policy import (
    CrucibleRunnerSafetyPolicyAuthenticator,
)
from custos.core.command_channel_report import CommandChannelReporter
from custos.core.credential_resolver import VaultRunnerCredentialResolverV1
from custos.core.deployment_controls import DeploymentControls
from custos.core.engine_lifecycle import (
    EngineLifecycleSupervisor,
    PositionTakeover,
    VenueCredentialRestrictionsCheck,
    takes_a_position_over,
)
from custos.core.engine_protocol import (
    EngineDependencyUnavailable,
    EngineLifecycleAuthority,
    EngineNodeCapacity,
    ExecutionEngineProtocol,
)
from custos.core.engine_safety import EngineSafetySupervisor
from custos.core.execution_reservation_store import PlatformOpeningGate, PlatformReservationStore
from custos.core.fallback_breaker import FallbackBreaker
from custos.core.live_admission import LiveAdmission
from custos.core.log import get_logger
from custos.core.machine_credential_vault import (
    MachineCredentialError,
    MachineCredentialHttpClient,
    MachineCredentialRejectedError,
    MachineCredentialTransportError,
    MachineCredentialVault,
)
from custos.core.nats_client import CrucibleNatsClient
from custos.core.nats_transport import (
    DevelopmentLocalNatsConnectionProfile,
    RunnerNatsConnectionProfile,
    RunnerNatsTransportConnectionProfile,
    RunnerNatsTransportError,
    RunnerNatsTransportSet,
    runner_nats_transport_domain,
)
from custos.core.order_reservation_boundary import RunnerReservationBoundary
from custos.core.per_key_vault import PerKeyVault
from custos.core.platform_process_fence import PlatformProcessRegistry
from custos.core.platform_process_identity import PlatformFenceError
from custos.core.readiness import AccountVerificationHealth, ReadinessFile, commands_overdue
from custos.core.runner_command_intake import (
    CommandDeliveryPolicy,
    CommandIntakeCoordinator,
    CrucibleRunnerCommandAuthenticator,
    VerifiedRunnerCommand,
)
from custos.core.runner_command_runtime import (
    RunnerCommandRuntimeCoordinator,
    RunningDeployment,
)
from custos.core.runner_control import (
    ControlUnavailable,
    RunnerControlServer,
    control_address,
)
from custos.core.runner_control_consumer import RunnerControlConsumerV1
from custos.core.runner_fact import (
    OPENING_RELEASE_FACT_KIND,
    RunnerCapabilityReceipt,
    RunnerFactAuthority,
    RunnerFactEmitter,
    RunnerFactIdentity,
    RunnerFactJetStreamPublisher,
    RunnerFactOutbox,
    RunnerRuntimeEnvironmentMetricsV1,
    RunnerStateStore,
    TerminalValuationSettings,
    UnreadableRefusalPendingStop,
    runner_command_binding_gap,
    runner_instance_binding_gap,
)
from custos.core.runner_fact_producer import (
    RunnerFactHost,
    RunnerFactProductionLoop,
    continue_taken_over_release,
    observe_pending_opening_release,
)
from custos.core.runner_fill_cap_report import RunnerFillCapReporter
from custos.core.runner_material_authority import RunnerMaterialAuthorityClient
from custos.core.runner_safety_policy import (
    DurableRunnerSafetyPolicyResolver,
    RunnerSafetyPolicyResolver,
    RunnerSafetyPolicyUnavailableError,
    log_runner_policy_decision,
)
from custos.core.runner_safety_policy_authority import RunnerSafetyPolicyAuthorityClient
from custos.core.runner_safety_policy_report import RunnerSafetyPolicyReporter
from custos.core.runner_toml import RunnerToml
from custos.core.runtime_admission import Admission, AdmissionInputs, evaluate
from custos.core.runtime_identity import (
    NOT_ADMITTED,
    RuntimeIdentityError,
    observe_runtime_identity,
    require_declared_runtime,
)
from custos.core.runtime_log_fact import RunnerRuntimeLogEmitter, RuntimeLogRedactor
from custos.core.venue_proxy import (
    VenueProxy,
    VenueProxyError,
    require_no_process_proxy,
    venue_proxy_from_environment,
)
from custos.engines.nautilus.runtime_loader import NautilusRuntimeEntryPointLoaderV1

if TYPE_CHECKING:
    from custos.engines.nautilus.binance_account_uid import BinanceAccountUids

log = logging.getLogger("custos")
# New code logs through structlog: this module's stdlib logger is configured with
# ``format="%(message)s"``, which renders no ``extra`` fields at all, so anything
# passed that way is dropped before it reaches an operator. The existing stdlib
# call sites stay as they are -- they are covered by a signed asset receipt and
# converting them belongs with re-issuing it.
_slog = get_logger("custos.supervision")

_AVAILABLE_ENGINES = {"nautilus", "sandbox-sim"}
# The default of ``_build_host``'s venue proxy: read CUSTOS_VENUE_PROXY_URL there.
_PROXY_FROM_ENVIRONMENT: Final = object()


class RunnerExecutionHost(ExecutionEngineProtocol, RunnerFactHost, Protocol):
    """One host used by both the execution and signed-fact runtime paths."""


def _load_ed25519_public_key(path: Path, *, label: str) -> Ed25519PublicKey:
    """Load the sole V1 format: canonical base64 of 32 raw Ed25519 bytes."""

    encoded = path.expanduser().resolve(strict=True).read_text(encoding="ascii").strip()
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError(f"{label} is not canonical base64") from exc
    if len(raw) != 32 or base64.b64encode(raw).decode("ascii") != encoded:
        raise ValueError(f"{label} must encode exactly 32 Ed25519 bytes")
    return Ed25519PublicKey.from_public_bytes(raw)


def _build_strategy_release_runtime(
    *,
    args: argparse.Namespace,
    state_store: RunnerStateStore,
    material_authority: RunnerMaterialAuthorityClient,
) -> tuple[StrategyReleaseArtifactResolverV1, StrategyArtifactRuntimeV1 | None]:
    required = {
        "release policy envelope": args.artifact_release_policy_envelope,
        "release policy key id": str(args.artifact_release_policy_key_id).strip(),
        "release policy public key": args.artifact_release_policy_public_key,
        "Sigstore trusted root": args.artifact_sigstore_trusted_root,
    }
    configured = {name: bool(value) for name, value in required.items()}
    if not any(configured.values()):
        return UnavailableStrategyReleaseArtifactResolverV1(), None
    missing = sorted(name for name, present in configured.items() if not present)
    if missing:
        raise ValueError(
            "production StrategyRelease configuration is incomplete: " + ", ".join(missing)
        )
    username = str(args.artifact_registry_username).strip()
    token = str(args.artifact_registry_token).strip()
    if bool(username) != bool(token):
        raise ValueError("artifact registry username and token must be configured together")
    registry = str(args.artifact_registry).strip().lower()
    credentials = (
        {registry: RegistryPullCredentialV1(username=username, token=token)} if username else {}
    )
    transport = HttpOciBlobTransportV1(
        allowed_registries=(registry,),
        credentials=credentials,
    )
    materializer = RegistryStrategyReleaseMaterializerV1(
        cache_root=args.artifact_cache_dir.expanduser().resolve(),
        transport=transport,
    )
    resolver = CrucibleStrategyReleaseArtifactResolverV1(
        authority=material_authority,
        materializer=materializer,
    )
    policy_envelope = args.artifact_release_policy_envelope.expanduser().resolve(strict=True)
    policy_public_key = args.artifact_release_policy_public_key.expanduser().resolve(strict=True)
    trusted_root = args.artifact_sigstore_trusted_root.expanduser().resolve(strict=True)
    runtime = StrategyArtifactRuntimeV1(
        state=state_store,
        config=ArtifactRuntimeConfigV1(
            local_verification=RunnerLocalArtifactVerificationConfig(
                signed_policy_envelope_bytes=policy_envelope.read_bytes(),
                policy_authority_key_id=str(args.artifact_release_policy_key_id).strip(),
                policy_authority_public_key=_load_ed25519_public_key(
                    policy_public_key,
                    label="artifact release policy public key",
                ),
                sigstore_trusted_root_bytes=trusted_root.read_bytes(),
                quarantine_parent=args.artifact_quarantine_dir.expanduser().resolve(),
            ),
            activation_parent=args.artifact_activation_dir.expanduser().resolve(),
            capability=ArtifactRuntimeCapabilityV1.production_ready(),
        ),
        sigstore_verifier=ProductionSigstoreVerifier(),
    )
    return resolver, runtime


def _terminal_valuation_settings(
    capability: RunnerCapabilityReceipt,
) -> TerminalValuationSettings | None:
    """Terminal valuation is produced only by a runner whose capability declares it.

    The consumer refuses the fact from a runner that did not declare it, so a
    runner without the flag stops instances with the lifecycle fact alone.
    """
    contracts = capability.capability_manifest.get("runner_fact_contracts", {})
    if contracts.get("settlement", {}).get("terminal_valuation") != "v1":
        return None
    from custos.engines.nautilus.venues import venue_for_connector

    return TerminalValuationSettings(venue_for_connector=venue_for_connector)


def _runner_fact_authority(
    capability: RunnerCapabilityReceipt,
    verified: Any,
) -> RunnerFactAuthority:
    command = verified.command
    capability.require_scope_bindings(
        projectors=("deployment_lifecycle",),
        trading_mode=command.trading_mode,
        deployment_instance_id=command.deployment_instance_id,
        deployment_spec_id=command.deployment_spec_id,
        deployment_spec_digest=command.deployment_spec_digest,
        strategy_id=command.strategy_id,
    )
    return RunnerFactAuthority(
        tenant_id=command.tenant_id,
        trading_mode=command.trading_mode,
        runner_id=command.runner_id,
        deployment_instance_id=command.deployment_instance_id,
        deployment_spec_id=command.deployment_spec_id,
        deployment_spec_digest=command.deployment_spec_digest,
        generation=command.generation,
        strategy_id=command.strategy_id,
        capability_version_id=capability.capability_version_id,
        capability_version=capability.capability_version,
        capability_manifest_digest=capability.manifest_digest,
    )


def _bind_live_admission(
    args: argparse.Namespace,
    admission: Admission,
    capability: RunnerCapabilityReceipt,
    observed_runtime: Mapping[str, Any],
) -> LiveAdmission:
    """Check the declared runtime, and hold an admission against it.

    A capability of another runtime ends the start, in every mode. One that declares the
    running runtime but not the admitted image only keeps live closed.
    """
    decision = admission.decision
    try:
        require_declared_runtime(
            capability.capability_manifest,
            observed_runtime,
            admission=decision if decision.accepted else None,
        )
    except RuntimeIdentityError as error:
        if error.code not in NOT_ADMITTED:
            raise
        decision = decision.refuse(error.code)
        print(decision.line("binding"), file=sys.stderr, flush=True)
    if decision.outcome != "absent":
        event = f"runtime_admission_{decision.outcome}"
        level = "info" if decision.accepted else "error"
        getattr(_slog, level)(
            event, reason_code=decision.reason_code, reason_class=decision.reason_class
        )
    return LiveAdmission(
        replace(admission, decision=decision),
        state_root=getattr(args, "production_state_root", None),
        capability=args.runner_capability,
    )


def _sign_admission_event(
    logs: RunnerRuntimeLogEmitter,
    authority_for: Callable[[Any], RunnerFactAuthority],
    live_commands: Callable[[], Sequence[Any]],
    level: str,
    event: str,
    fields: Mapping[str, Any],
    verified: Any,
) -> bool:
    """Sign one admission event for its deployment, or for every live one that runs."""

    commands = live_commands() if verified is None else (verified,)
    for row in commands:
        logs.emit_sync(
            authority_for(row),
            level={"info": "INFO", "warning": "WARN", "error": "ERROR"}[level],
            component="custos.live_admission",
            message=event,
            structured_fields=dict(fields),
            correlation_id=uuid4(),
        )
    return bool(commands)


async def _watch_machine_authority(
    stop: asyncio.Event,
    *,
    backend_url: str,
    machine_credential: object,
    require_live: bool = False,
    local_check_secs: float = 1.0,
    remote_check_secs: float = 30.0,
) -> None:
    """Stop on explicit invalidation while tolerating transport outages."""
    authority = MachineCredentialHttpClient(backend_url, machine_credential)  # type: ignore[arg-type]
    elapsed = 0.0
    while not stop.is_set():
        try:
            machine_credential.assert_active()  # type: ignore[attr-defined]
        except MachineCredentialError as exc:
            log.error(
                "machine_authority_invalidated",
                extra={"error_type": type(exc).__name__},
            )
            stop.set()
            return
        elapsed += local_check_secs
        if elapsed >= remote_check_secs:
            elapsed = 0.0
            try:
                if require_live:
                    await asyncio.to_thread(authority.verify_active, require_live=True)
                else:
                    await asyncio.to_thread(authority.verify_active)
            except MachineCredentialTransportError as exc:
                log.warning(
                    "machine_authority_check_unavailable",
                    extra={"error_type": type(exc).__name__},
                )
            except (MachineCredentialRejectedError, MachineCredentialError) as exc:
                log.error(
                    "machine_authority_rejected",
                    extra={"error_type": type(exc).__name__},
                )
                stop.set()
                return
        try:
            await asyncio.wait_for(stop.wait(), timeout=local_check_secs)
        except TimeoutError:
            pass


async def _watch_nats_transport_authority(
    stop: asyncio.Event,
    profiles: dict[str, RunnerNatsConnectionProfile],
    *,
    check_secs: float = 1.0,
) -> None:
    """Stop execution on local expiry or broker authorization denial."""

    while not stop.is_set():
        for trading_mode, profile in profiles.items():
            try:
                profile.assert_active()
            except RunnerNatsTransportError as exc:
                log.error(
                    "nats_transport_authority_invalidated",
                    extra={
                        "trading_mode": trading_mode,
                        "error_type": type(exc).__name__,
                    },
                )
                stop.set()
                return
        try:
            await asyncio.wait_for(stop.wait(), timeout=check_secs)
        except TimeoutError:
            pass


def _build_vault(args: argparse.Namespace) -> PerKeyVault:
    """Build the runtime vault reader.

    Always ``PerKeyVault``; no ``MockVault`` runtime fallback. Dev/paper
    users must provision at least one credential via ``arx-runner vault
    put`` before ``arx-runner start`` — the reconciler only ever calls
    ``decrypt`` for a spec that actually references a credential_id, so
    a runner that never runs a live spec never opens the vault.
    """
    return PerKeyVault(
        vault_dir=args.vault_dir,
        tenant_id=args.tenant_id,
        initiator=args.runner_id,
    )


def _advertises_opening_release(capability: RunnerCapabilityReceipt) -> bool:
    manifest = capability.capability_manifest
    return (
        manifest.get("fact_kind_projectors", {}).get(OPENING_RELEASE_FACT_KIND) == "risk"
        and manifest.get("runner_fact_contracts", {}).get("risk", {}).get("opening_release") == "v1"
    )


def _require_opening_release_transport(
    capability: RunnerCapabilityReceipt,
    profiles: dict[str, RunnerNatsConnectionProfile],
) -> None:
    if not _advertises_opening_release(capability):
        return
    if not profiles:
        raise RunnerNatsTransportError("opening release requires authenticated control transport")
    for mode, profile in profiles.items():
        if not isinstance(profile, RunnerNatsTransportConnectionProfile):
            raise RunnerNatsTransportError(
                "opening release requires authenticated control transport"
            )
        if (
            profile.tenant_id != capability.tenant_id
            or profile.runner_id != capability.runner_id
            or profile.trading_mode != mode
        ):
            raise RunnerNatsTransportError("opening release transport has another identity")
        profile.credential.require_opening_release_channel()


def _build_host(
    args: argparse.Namespace,
    *,
    fact_emitter: RunnerFactEmitter | None = None,
    capability_receipt: RunnerCapabilityReceipt | None = None,
    runner_safety_boundary_factory=None,
    platform_process_fence=None,
    native_runtime_artifact_identity=None,
    state_store: RunnerStateStore | None = None,
    ledger_credential_resolver=None,
    papertrade_stop_credential_resolver=None,
    venue_proxy: VenueProxy | None | object = _PROXY_FROM_ENVIRONMENT,
    venue_account_uids: BinanceAccountUids | None = None,
) -> RunnerExecutionHost:
    """Pick the execution engine host from the clean-break ``--engine`` enum.

    ``nautilus`` selects the real ``NtTradingNodeHost`` and ``sandbox-sim``
    selects the deterministic sandbox-only simulator. Execution admission rejects
    testnet and live before the simulator can deploy. The daemon passes the venue
    proxy it read once; without one the host reads ``CUSTOS_VENUE_PROXY_URL`` itself.
    """
    engine = getattr(args, "engine", "nautilus")
    if engine not in _AVAILABLE_ENGINES:
        raise SystemExit(
            f"engine {engine!r} is not available "
            f"(available: {', '.join(sorted(_AVAILABLE_ENGINES))})"
        )
    if (
        capability_receipt is not None
        and _advertises_opening_release(capability_receipt)
        and (engine != "nautilus" or platform_process_fence is None)
    ):
        raise PlatformFenceError("platform_registry_unavailable")
    if engine == "nautilus":
        from custos.engines.nautilus.host import NtTradingNodeHost

        if venue_proxy is _PROXY_FROM_ENVIRONMENT:
            try:
                venue_proxy = venue_proxy_from_environment(os.environ)
            except VenueProxyError as error:
                raise SystemExit(str(error)) from None
        if venue_proxy is not None and not isinstance(venue_proxy, VenueProxy):
            raise TypeError("the venue proxy must be a VenueProxy or None")
        if venue_proxy is not None:
            _slog.info("runner_venue_proxy_configured", proxy=venue_proxy.redacted)
        return NtTradingNodeHost(
            tenant_id=args.tenant_id,
            runner_id=args.runner_id,
            runner_fact_emitter=fact_emitter,
            capability_receipt=capability_receipt,
            runner_safety_boundary_factory=runner_safety_boundary_factory,
            platform_process_fence=platform_process_fence,
            native_runtime_artifact_identity=native_runtime_artifact_identity,
            state_store=state_store,
            state_root=getattr(args, "production_state_root", None),
            ledger_credential_resolver=ledger_credential_resolver,
            papertrade_stop_credential_resolver=papertrade_stop_credential_resolver,
            venue_proxy=venue_proxy,
            venue_account_uids=venue_account_uids,
            source_inbox_path=(
                args.source_runner_options.inbox_path
                if getattr(args, "source_runner_options", None) is not None
                else None
            ),
        )
    if engine == "sandbox-sim":
        from custos.engines.nautilus.sandbox_runner_fact_host import (
            SandboxRunnerFactHost,
        )

        return SandboxRunnerFactHost(
            tenant_id=args.tenant_id,
            capability_receipt=capability_receipt,
        )
    raise SystemExit(f"unhandled engine {engine!r}")


def _engine_node_capacity(engine: str, host: object) -> EngineNodeCapacity | None:
    """The one-node limit the command coordinator must check before activation.

    The nautilus engine runs one node per runner process, so its host has to say
    which instance holds it; a host that cannot say so is refused at startup
    rather than discovered at the second deployment. The sandbox simulator has no
    such limit.
    """

    if engine != "nautilus":
        return None
    if not isinstance(host, EngineNodeCapacity):
        raise RuntimeError("the nautilus engine host does not report which instance holds its node")
    return host


def _daemon_venue_proxy(
    environ: Mapping[str, str], *, engine: str, live_enabled: bool
) -> VenueProxy | None:
    """Read the venue proxy once, for the engine host and the credential reading alike.

    A runner that may start live refuses process-wide proxy variables: the
    engine's clients could follow them while the runner's own reads follow only
    the venue proxy, and a key's IP restriction would then be checked from one
    address and used from another.
    """

    if engine != "nautilus":
        return None
    try:
        proxy = venue_proxy_from_environment(environ)
        if live_enabled:
            require_no_process_proxy(environ)
    except VenueProxyError as error:
        raise SystemExit(str(error)) from None
    return proxy


def _venue_credential_restrictions(
    engine: str, venue_proxy: VenueProxy | None
) -> VenueCredentialRestrictionsCheck | None:
    """The venue's own reading of a real-venue credential, asked before an engine starts.

    Only the nautilus engine reaches a real venue; without a check the lifecycle
    refuses every live start. The reading goes through the same operator proxy as
    the engine's own clients, because a key's IP restriction names the address the
    venue sees.
    """

    if engine != "nautilus":
        return None
    from custos.engines.nautilus.binance_key_restrictions import (
        binance_credential_restrictions_check,
    )

    return binance_credential_restrictions_check(proxy=venue_proxy)


def _venue_account_uids(engine: str, venue_proxy: VenueProxy | None) -> BinanceAccountUids | None:
    """The accounts this process reads, shared by the start check and the engine host."""

    if engine != "nautilus":
        return None
    from custos.engines.nautilus.binance_account_uid import BinanceAccountUids

    return BinanceAccountUids(proxy=venue_proxy)


_CONTROL_CLOSE_SECS: Final = 5.0
_TAKEOVER_REST_LIMITS: Final = {
    "connect_secs": 5.0,
    "read_secs": 10.0,
    "total_secs": 15.0,
    "receive_window_ms": 5_000,
}


def _position_takeover(
    engine: str,
    *,
    state_store: Any,
    capability: RunnerCapabilityReceipt | None,
    fact_emitter: Any,
    venue_proxy: VenueProxy | None,
    host: Any,
) -> PositionTakeover | None:
    """What settles a released deployment's books with its account before it starts again.

    None where nothing can be signed or no real venue is reached; the lifecycle then refuses
    to start such a deployment again.
    """

    if engine != "nautilus" or capability is None or fact_emitter is None:
        return None
    from custos.engines.nautilus.binance_account_reader import BinanceAccountReader
    from custos.engines.nautilus.binance_position_takeover import BinancePositionTakeover
    from custos.engines.nautilus.binance_rest import BinanceRestClient, RestLimits

    def reader(trading_mode: str, credential: Mapping[str, Any]) -> BinanceAccountReader:
        client = BinanceRestClient(
            trading_mode=trading_mode,
            credential=credential,
            limits=RestLimits(**_TAKEOVER_REST_LIMITS),
            proxy=venue_proxy,
        )
        return BinanceAccountReader(client.reads())

    return BinancePositionTakeover(
        store=state_store,
        emitter=fact_emitter,
        authority_for=partial(_runner_fact_authority, capability),
        reader_for=reader,
        host=host,
        continue_release=partial(
            continue_taken_over_release,
            host=host,
            state_store=state_store,
            manifest=capability.capability_manifest,
        ),
        logs=RunnerRuntimeLogEmitter(
            emitter=fact_emitter, capability=capability, redactor=RuntimeLogRedactor()
        ),
    )


def _build_engine_lifecycle(
    *,
    engine: str,
    host: object,
    state_store: object,
    live_admission: LiveAdmission,
    venue_proxy: VenueProxy | None,
    venue_account_uids: BinanceAccountUids | None = None,
    material_authority: RunnerMaterialAuthorityClient | None = None,
    position_takeover: PositionTakeover | None = None,
) -> EngineLifecycleSupervisor:
    return EngineLifecycleSupervisor(
        engine=host,
        state_store=state_store,
        artifact_capability=ArtifactRuntimeCapabilityV1.production_ready(),
        live_admission=live_admission,
        restart_refusal=material_authority.restart_refusal if material_authority else None,
        venue_credential_restrictions=_venue_credential_restrictions(engine, venue_proxy),
        venue_account_identity=(
            venue_account_uids.require if venue_account_uids is not None else None
        ),
        position_takeover=position_takeover,
    )


def _compose_host_and_lifecycle(
    args: argparse.Namespace,
    *,
    environ: Mapping[str, str],
    live_admission: LiveAdmission,
    state_store: object,
    material_authority: RunnerMaterialAuthorityClient | None = None,
    **host_options: Any,
) -> tuple[RunnerExecutionHost, EngineLifecycleSupervisor]:
    """Build the engine host and its lifecycle around the one venue proxy read here.

    Live is enabled exactly when the runtime was admitted at startup. The proxy is read
    once and handed to both the host's clients and the credential reading, so the
    venue sees the key from the address its IP restriction names; a runner that may
    start live first refuses process-wide proxy variables.
    """

    engine = getattr(args, "engine", "nautilus")
    venue_proxy = _daemon_venue_proxy(
        environ, engine=engine, live_enabled=live_admission.decision.accepted
    )
    venue_account_uids = _venue_account_uids(engine, venue_proxy)
    host = _build_host(
        args,
        state_store=state_store,
        venue_proxy=venue_proxy,
        venue_account_uids=venue_account_uids,
        **host_options,
    )
    lifecycle = _build_engine_lifecycle(
        engine=engine,
        host=host,
        state_store=state_store,
        live_admission=live_admission,
        venue_proxy=venue_proxy,
        venue_account_uids=venue_account_uids,
        material_authority=material_authority,
        position_takeover=_position_takeover(
            engine,
            state_store=state_store,
            capability=host_options.get("capability_receipt"),
            fact_emitter=host_options.get("fact_emitter"),
            venue_proxy=venue_proxy,
            host=host,
        ),
    )
    return host, lifecycle


_HOLD_RETRY_SECS: Final = 5.0


async def _retry_unrecorded_holds(controls: DeploymentControls, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=_HOLD_RETRY_SECS)
        except TimeoutError:
            await controls.retry_unrecorded()


async def _start_local_control(
    *,
    tasks: list[asyncio.Task],
    stop: asyncio.Event,
    state_path: Path,
    command_runtime: RunnerCommandRuntimeCoordinator,
    host: Any,
    state_store: RunnerStateStore,
    capability: RunnerCapabilityReceipt,
    fact_emitter: RunnerFactEmitter,
    position_takeover: PositionTakeover | None,
    live_admission: LiveAdmission,
) -> RunnerControlServer | None:
    """Answer ``arx-runner control``. Without it the runner trades on and says so.

    What only a command can end then stays as it is, which is the narrower state.
    """

    async def differences(running: RunningDeployment) -> tuple[str, ...]:
        mode = str(running.verified.command.trading_mode)
        if not takes_a_position_over(running.runtime_spec, mode):
            return ()
        if position_takeover is None:
            return ("account_not_readable",)
        return await position_takeover.differences(
            verified=running.verified,
            runtime_spec=running.runtime_spec,
            credential=running.credential,
        )

    controls = DeploymentControls(
        runtime=command_runtime,
        host=host,
        store=state_store,
        authority_for=partial(_runner_fact_authority, capability),
        compose=RunnerRuntimeLogEmitter(
            emitter=fact_emitter, capability=capability, redactor=RuntimeLogRedactor()
        ).compose,
        differences=differences,
        restart_refusal=live_admission.restart_refusal,
    )
    try:
        server = RunnerControlServer(control_address(state_path), controls.handlers())
        await server.start()
    except (ControlUnavailable, OSError) as error:
        _slog.error("runner_local_control_unavailable", error_type=type(error).__name__)
        return None
    tasks.append(
        asyncio.create_task(
            _retry_unrecorded_holds(controls, stop), name="runner-reduce-only-persistence"
        )
    )
    return server


async def _close_local_control(server: RunnerControlServer | None) -> None:
    """Take no more commands, and leave one under way a moment to answer."""
    if server is None:
        return
    try:
        await asyncio.wait_for(server.close(), _CONTROL_CLOSE_SECS)
    except TimeoutError:
        _slog.warning("runner_local_control_left_unanswered")


async def _settle_refusal_pending_stops(state_store, command_runtime) -> dict[str, str]:
    """Settle the refusals the last process kept while their node could not be stopped.

    That node ended with its process, so nothing of the instance runs now. A kept
    conflict is signed here, before anything is recovered: its instance's desired
    command is still the earlier one, which recovery would otherwise start again
    under a fact that says it is stopped. Signing it quarantines the instance, so
    recovery passes it over. A conflict that cannot be signed stays kept and its
    instance stays out of recovery while the runtime retries it. Any other kept
    refusal is cleared: its command is the desired one and recovery takes it again.
    """

    held: dict[str, str] = {}
    for pending in await state_store.list_refusal_pending_stops():
        if isinstance(pending, UnreadableRefusalPendingStop):
            instance = str(pending.deployment_instance_id)
            held[instance] = "refusal_pending_stop_unreadable"
            _slog.error("refusal_pending_stop_unreadable", deployment_instance_id=instance)
            continue
        command = pending.verified.command
        fields = {
            "deployment_instance_id": str(command.deployment_instance_id),
            "generation": command.generation,
            "command_fingerprint": pending.verified.command_fingerprint,
            "outcome": pending.outcome,
            "reason_code": pending.reason_code,
            "stage": pending.stage,
            "attempts": pending.attempts,
        }
        if pending.outcome == "conflict":
            try:
                await state_store.commit_verified_terminal_outcome(
                    delivery_id=pending.delivery_id,
                    verified=pending.verified,
                    outcome="conflict",
                    reason_code=pending.reason_code,
                )
            except Exception as error:  # noqa: BLE001 - the instance is kept down instead
                _slog.error(
                    "refusal_pending_conflict_unsigned_after_restart",
                    **fields,
                    error_type=type(error).__name__,
                )
                held[str(command.deployment_instance_id)] = "refusal_pending_conflict_unsigned"
                command_runtime.resume_pending_conflict(pending)
                continue
            _slog.warning("refusal_pending_conflict_signed_after_restart", **fields)
            continue
        await state_store.delete_refusal_pending_stop(pending.verified)
        _slog.error("refusal_pending_stop_cleared_on_restart", **fields)
    return held


async def _start_command_intake(
    *,
    state_store,
    command_runtime,
    capability,
    control_consumer,
    clients,
    enabled_modes,
    stop: asyncio.Event,
) -> list[asyncio.Task]:
    """Settle the kept refusals, then take commands, then schedule recoveries.

    The refusals are settled first: a command taken before then could find a record
    the last process left, and acknowledge a redelivery that no background stop is
    left to sign, or take an instance over whose conflict is still unsigned.
    Returns the control consumers' tasks.
    """

    held = await _settle_refusal_pending_stops(state_store, command_runtime)
    subscriptions = {mode: await clients[mode].subscribe_control() for mode in enabled_modes}
    tasks = [
        asyncio.create_task(
            control_consumer.run(client=clients[mode], subscription=subscription, stop=stop),
            name=f"crucible-runner-control-{mode}",
        )
        for mode, subscription in subscriptions.items()
    ]

    async def before_running(mode: str) -> bool:
        if mode not in subscriptions or stop.is_set():
            return False
        confirmed = await control_consumer.wait_for_startup(clients[mode])
        return confirmed and not stop.is_set()

    try:
        await _recover_durable_commands(
            before_running=before_running,
            state_store=state_store,
            command_runtime=command_runtime,
            capability=capability,
            held=held,
        )
    except BaseException:
        # The caller never receives these tasks, so it could not cancel them: a
        # consumer must not go on taking commands while the runner shuts down.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    return tasks


async def _recover_durable_commands(
    *,
    state_store,
    command_runtime,
    capability,
    held: Mapping[str, str] | None = None,
    before_running: Callable[[str], Awaitable[bool]] | None = None,
) -> None:
    """Schedule the recovery of every recoverable desired command.

    ``held`` names each instance left down because a pending refusal was
    unreadable or a conflict could not be signed after the restart.
    """

    identities = await state_store.list_recoverable_desired_command_identities()
    recoverable: list[tuple[int, VerifiedRunnerCommand]] = []
    for identity in identities:
        if held and str(identity.deployment_instance_id) in held:
            _slog.error(
                "durable_command_recovery_skipped",
                deployment_instance_id=str(identity.deployment_instance_id),
                generation=identity.generation,
                lifecycle_state=identity.lifecycle_state,
                reason=held[str(identity.deployment_instance_id)],
            )
            continue
        # The same criterion a fresh command meets before anything is activated:
        # a command acknowledged while unbound waits here for a capability that
        # binds it, and is applied or refused, and reported, once it does. That
        # holds for a stop, pause or archive as much as for a start. One that is
        # never bound stays kept: a start is logged at every startup, since an
        # operator expects that instance to run; a stop, pause or archive (the
        # instance was never started here) is logged at the first startup that
        # finds it unbound, and again only when the command or the reason changes.
        binding_gap = runner_instance_binding_gap(
            capability,
            trading_mode=identity.trading_mode,
            deployment_instance_id=identity.deployment_instance_id,
            deployment_spec_id=identity.deployment_spec_id,
            deployment_spec_digest=identity.deployment_spec_digest,
            strategy_id=identity.strategy_id,
        )
        if binding_gap is not None:
            if identity.lifecycle_state != "running" and not (
                await state_store.note_kept_command_unbound(identity, binding_gap=binding_gap)
            ):
                continue
            _slog.info(
                "durable_command_recovery_skipped",
                deployment_instance_id=str(identity.deployment_instance_id),
                generation=identity.generation,
                lifecycle_state=identity.lifecycle_state,
                reason="not_bound_by_current_capability",
                binding_gap=binding_gap,
            )
            continue
        durable = await state_store.load_durable_desired_command(identity.deployment_instance_id)
        command = durable.command
        verified = VerifiedRunnerCommand(
            command=command,
            command_fingerprint=durable.command_fingerprint,
            verification_receipt=durable.verification_receipt,
        )
        state = await state_store.load_engine_lifecycle_state(verified)
        if command.lifecycle_state != "running":
            if state.stop_reap_pending:
                # The stop's node was still being reaped and its settlement has not
                # committed; recover_pending_stops owns it and runs first. Applying
                # it here would commit nothing and claim a recovery.
                _slog.warning(
                    "durable_command_recovery_skipped",
                    deployment_instance_id=str(identity.deployment_instance_id),
                    generation=identity.generation,
                    lifecycle_state=identity.lifecycle_state,
                    reason="stop_reap_pending",
                )
                continue
            recoverable.append((0, verified))
            continue
        recoverable.append((1 if state.desired_status == "applied" else 2, verified))
    # Commands that stop an instance come first. A Papertrade STOP can reclaim
    # the original account and take the engine slot until the exit is proved.
    # Among running commands, instances that were running before the
    # restart come next: on an engine that runs one node per process the first
    # recovery holds it, and a command that was only recorded is the one refused
    # as occupied. The sort is stable, so each group keeps the store's order.
    recoverable.sort(key=lambda item: item[0])
    # Recovery waits for the engine and therefore for the venue; it runs in the
    # background so the runner is ready, reporting and taking commands meanwhile,
    # and one deployment that cannot recover leaves the rest alone.
    ordered = [verified for _recorded, verified in recoverable]
    if before_running is not None and any(v.command.lifecycle_state == "running" for v in ordered):
        command_runtime.schedule_recoveries(ordered, before_running=before_running)
    else:
        command_runtime.schedule_recoveries(ordered)


def _build_policy_renewal_notifier(
    *,
    boundaries: Mapping[str, RunnerReservationBoundary],
    safety_policy_resolver: RunnerSafetyPolicyResolver,
):
    """Carry a freshly recorded policy to the boundaries already running under it.

    Recording a renewal advances the durable head, and reserving requires a
    boundary's policy to *be* that head -- so without this a routine renewal refuses
    every new order from a strategy that is otherwise perfectly healthy.

    The control consumer does not know what a boundary is and should not: it calls
    this once the policy is durably committed, and what that means is decided here.

    A policy is signed per trading mode, so a renewal reaches the boundaries of that
    mode and no others. A runner with several modes enabled receives renewals for
    each of them on its own subject; handing every one of them to every boundary
    replaced ceilings nobody had renewed, and exposure that was legitimate under the
    deployment's own policy tripped the breaker on the next evaluation.
    """

    async def notify(trading_mode: str) -> None:
        limits = await safety_policy_resolver.resolve(trading_mode)
        if not limits.owner_policy or limits.policy_id is None:
            _slog.warning(
                "runner_policy_renewal_not_adopted",
                trading_mode=trading_mode,
            )
            return
        adopted = 0
        for instance_id, boundary in tuple(boundaries.items()):
            if boundary.trading_mode != trading_mode:
                continue
            boundary.adopt_policy(limits.policy_id, limits.breaker, trading_mode=trading_mode)
            adopted += 1
            _slog.info(
                "runner_policy_renewal_adopted",
                deployment_instance_id=instance_id,
                trading_mode=trading_mode,
                policy_id=str(limits.policy_id),
            )
        if adopted == 0:
            # Not an error: a mode is enabled before anything is deployed into it,
            # and renewals keep arriving while it is empty. Said out loud anyway, so
            # "the renewal never reached my deployment" has an answer either way.
            _slog.info(
                "runner_policy_renewal_no_boundary",
                trading_mode=trading_mode,
                policy_id=str(limits.policy_id),
            )

    return notify


def _breaker_state_writer(state_store, deployment_instance_id: str):
    """Bind the breaker's state callback to this instance's durable row."""

    def write(peak_equity, frozen: bool, reason_code: str | None) -> None:
        state_store.record_breaker_state_sync(
            deployment_instance_id=deployment_instance_id,
            peak_equity=peak_equity,
            frozen=frozen,
            reason_code=reason_code,
        )

    return write


def _build_runner_safety_boundary_factory(
    *,
    state_store,
    safety_policy_resolver: RunnerSafetyPolicyResolver,
    boundaries: dict[str, RunnerReservationBoundary] | None = None,
):
    async def build(spec: dict):
        try:
            limits = await safety_policy_resolver.resolve(str(spec["trading_mode"]))
        except RunnerSafetyPolicyUnavailableError as exc:
            raise EngineDependencyUnavailable(
                "verified runner safety policy is not available yet"
            ) from exc
        if not limits.owner_policy or limits.policy_id is None:
            raise EngineDependencyUnavailable(
                "runner safety execution requires a durable verified owner policy"
            )

        instance_id = str(spec["deployment_instance_id"])
        prior_boundary = boundaries.get(instance_id) if boundaries is not None else None
        if prior_boundary is not None:
            breaker = prior_boundary.fallback_breaker
        else:
            # A fresh registry means a restarted daemon, not a fresh deployment. The
            # breaker's contract is "frozen until an operator intervenes", so the trip
            # and the drawdown high-water mark have to come back off disk before this
            # boundary is handed to anything that can place an order.
            breaker = FallbackBreaker(
                limits.breaker,
                on_state_change=_breaker_state_writer(state_store, instance_id),
            )
            durable = state_store.load_breaker_state_sync(instance_id)
            if durable is not None:
                breaker.restore(peak_equity=durable.peak_equity, frozen=durable.frozen)
                if durable.frozen:
                    log.warning(
                        "fallback_breaker_freeze_restored",
                        extra={
                            "deployment_instance_id": instance_id,
                            "reason_code": durable.reason_code,
                        },
                    )
        breaker.apply_config(limits.breaker)
        boundary = RunnerReservationBoundary(
            store=PlatformReservationStore(state_store, deployment_instance_id=UUID(instance_id)),
            runtime_id=UUID(instance_id),
            policy_id=limits.policy_id,
            fallback_breaker=breaker,
            trading_mode=str(spec["trading_mode"]),
            reduction_claims="platform_memory",
            platform_opening_gate=PlatformOpeningGate(
                state_store, EngineLifecycleAuthority.from_spec(spec)
            ),
        )
        # A local emergency hold closes the gate before its signed record
        # commits. Rebuilding the engine must not clear it on a failed write.
        if prior_boundary is not None and prior_boundary.reduce_only is not None:
            boundary.enter_reduce_only(prior_boundary.reduce_only)
        if boundaries is not None:
            boundaries[instance_id] = boundary
        return boundary

    return build


# How long to let a deployment finish starting before guarding it regardless.
#
# The same bound, for the same reason, as the offline lane's
# ``offline.safety.READINESS_TIMEOUT_SECS``: NautilusTrader announces its own
# ``reconciliation_startup_delay_secs`` (default 10) and measured startup
# reconciliation has completed around 5s in, so this is an order of magnitude above
# it. Waiting slightly too long leaves a short unguarded window on a deployment that
# is not trading yet; giving up too early is the fail-closed trip this exists to
# avoid, and since the freeze became durable that trip needs an operator to lift.
SIGNED_SUPERVISION_READINESS_TIMEOUT_SECS: Final = 120.0


class _SupervisionStartups:
    """Holds each deployment at the start line until it has finished starting.

    A deployment whose account balance has not arrived yet reports an unreliable
    snapshot, and the supervisor reads unreliable as having lost the view of a
    *running* deployment -- so it fails closed on data that has not landed rather
    than on exposure that exists. The offline lane measured exactly this on
    2026-08-01, 116ms before the balance came in.

    Waiting is not exempting: past the bound a deployment is evaluated regardless,
    which fails closed, and that is the right way round.

    Readiness is asked every round rather than latched. The deployment instance id
    names the deployment, not the run: a node that restarts -- automatically, or as
    a same-generation replacement -- keeps it, so a latch taken by the first node
    answers for the second one, which has not reconciled yet. What is remembered
    here is only enough to say each thing once and to know when a wait began.
    """

    def __init__(self, timeout_secs: float) -> None:
        self._timeout_secs = timeout_secs
        self._ready: set[str] = set()
        self._waiting_since: dict[str, float] = {}
        self._announced: set[str] = set()
        self._timed_out: set[str] = set()
        self._probeless: set[str] = set()

    def retain(self, active: Collection[str]) -> None:
        """Forget deployments that are no longer running.

        Not only hygiene: an id that comes back is a new deployment and has to start
        a fresh window, rather than inherit the one the previous occupant left open.
        """
        live = set(active)
        self._ready &= live
        self._announced &= live
        self._timed_out &= live
        self._probeless &= live
        self._waiting_since = {
            instance: since for instance, since in self._waiting_since.items() if instance in live
        }

    async def may_evaluate(self, host: object, deployment_instance_id: str) -> bool:
        probe = getattr(host, "deployment_ready", None)
        if not callable(probe):
            # Evaluated exactly as before, but said once: a safety check that is
            # quietly not running is worse than one that is loudly not.
            if deployment_instance_id not in self._probeless:
                self._probeless.add(deployment_instance_id)
                _slog.warning(
                    "signed_supervision_readiness_unknown",
                    deployment_instance_id=deployment_instance_id,
                )
            return True

        since = self._waiting_since.setdefault(deployment_instance_id, time.monotonic())
        if await probe(deployment_instance_id):
            if deployment_instance_id not in self._ready:
                self._ready.add(deployment_instance_id)
                self._announced.discard(deployment_instance_id)
                self._timed_out.discard(deployment_instance_id)
                _slog.info(
                    "signed_supervision_evaluating",
                    deployment_instance_id=deployment_instance_id,
                    waited_seconds=round(time.monotonic() - since, 3),
                )
            return True

        if deployment_instance_id in self._ready:
            # It was ready and is not any more. Whatever is holding the deployment
            # now has its own startup to finish, so the window reopens instead of
            # carrying the previous run's verdict across.
            self._ready.discard(deployment_instance_id)
            self._announced.discard(deployment_instance_id)
            self._timed_out.discard(deployment_instance_id)
            since = self._waiting_since[deployment_instance_id] = time.monotonic()
            _slog.info(
                "signed_supervision_restart_awaiting_readiness",
                deployment_instance_id=deployment_instance_id,
                timeout_seconds=self._timeout_secs,
            )

        if time.monotonic() - since >= self._timeout_secs:
            if deployment_instance_id not in self._timed_out:
                self._timed_out.add(deployment_instance_id)
                _slog.error(
                    "signed_supervision_readiness_timeout",
                    deployment_instance_id=deployment_instance_id,
                    timeout_seconds=self._timeout_secs,
                )
            return True

        if deployment_instance_id not in self._announced:
            self._announced.add(deployment_instance_id)
            _slog.info(
                "signed_supervision_awaiting_readiness",
                deployment_instance_id=deployment_instance_id,
                timeout_seconds=self._timeout_secs,
            )
        return False


async def _run_signed_safety_supervision(
    stop: asyncio.Event,
    *,
    host: RunnerExecutionHost,
    boundaries: Mapping[str, RunnerReservationBoundary],
    interval_secs: float,
    readiness_timeout_secs: float = SIGNED_SUPERVISION_READINESS_TIMEOUT_SECS,
) -> None:
    if interval_secs <= 0:
        raise ValueError("signed safety supervision interval must be positive")
    startups = _SupervisionStartups(readiness_timeout_secs)
    while not stop.is_set():
        deployments = tuple(host.runner_fact_deployments())
        startups.retain({deployment.deployment_instance_id for deployment in deployments})
        for deployment in deployments:
            boundary = boundaries.get(deployment.deployment_instance_id)
            if boundary is None:
                raise RuntimeError("active signed deployment has no runner safety boundary")
            if not await startups.may_evaluate(host, deployment.deployment_instance_id):
                continue
            await EngineSafetySupervisor(
                engine=host,
                breaker=boundary.fallback_breaker,
            ).evaluate_once(deployment.deployment_instance_id)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_secs)
        except TimeoutError:
            continue


async def _run_safety_policy_reports(
    stop: asyncio.Event, *, reporter: RunnerSafetyPolicyReporter, interval_secs: float
) -> None:
    """Report the policy in use for each deployment soon after it starts running."""

    while not stop.is_set():
        await reporter.introduce()
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_secs)
        except TimeoutError:
            continue


async def _run_fill_cap_reports(
    stop: asyncio.Event, *, reporter: RunnerFillCapReporter, interval_secs: float
) -> None:
    """Lift what fills over a cap latched once it no longer holds, and report both ends."""

    while not stop.is_set():
        await reporter.observe()
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_secs)
        except TimeoutError:
            continue


async def _synchronize_runner_safety_policies(
    *,
    authority: RunnerSafetyPolicyAuthorityClient,
    state_store: RunnerStateStore,
    trading_modes: list[str],
) -> None:
    for trading_mode in trading_modes:
        verified = await authority.resolve_current(trading_mode)
        decision = await state_store.record_verified_runner_safety_policy(verified)
        log_runner_policy_decision(verified.policy, decision)
        log.info(
            "runner_safety_policy_bootstrapped",
            extra={
                "trading_mode": trading_mode,
                "policy_id": str(verified.policy.policy_id),
                "revision": verified.policy.revision,
                "identity_decision": decision.decision.value,
            },
        )


async def _supervise_long_running_tasks(tasks: list[asyncio.Task], stop: asyncio.Event) -> None:
    """Fail the daemon when a long-running task exits before an intentional stop."""

    if not tasks:
        return
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    failure: BaseException | None = None
    failed_name = "unnamed"
    for task in done:
        failed_name = task.get_name()
        if task.cancelled():
            if not stop.is_set():
                failure = RuntimeError("long-running task was unexpectedly cancelled")
            continue
        task_error = task.exception()
        if task_error is not None:
            failure = task_error
            break
        if not stop.is_set():
            failure = RuntimeError("long-running task exited unexpectedly")
            break
    stop.set()
    for task in pending:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    if failure is not None:
        raise RuntimeError(f"long-running task {failed_name!r} failed: {failure}") from failure


async def _shutdown_in_order(
    *,
    stop: asyncio.Event,
    tasks: list[asyncio.Task],
    host: object | None,
    fact_outbox: RunnerFactOutbox,
    fact_publisher: object,
    clients: Mapping[str, object],
    command_runtime: object | None = None,
) -> None:
    """Stop intake/tasks and recoveries, stop deployments, flush facts, close transports."""

    stop.set()
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    # A recovery still starting an engine must end before the host closes, or
    # it could start one on a host that has already been told to stop.
    close_recoveries = getattr(command_runtime, "close_recoveries", None)
    if callable(close_recoveries):
        await close_recoveries()
    # So is a background stop of a kept refusal; the next startup settles its record.
    close_pending_stops = getattr(command_runtime, "close_pending_stops", None)
    if callable(close_pending_stops):
        await close_pending_stops()
    try:
        close_host = getattr(host, "close", None)
        if callable(close_host):
            await close_host()
        try:
            # Both queues share the publisher. Give a stalled first pass one
            # retry, then require progress within the existing eight rounds.
            for attempt in range(8):
                delivered = await fact_publisher.drain_once()  # type: ignore[attr-defined]
                batches, signals = await fact_outbox.pending_counts()
                if not (batches or signals) or (attempt > 0 and delivered == 0):
                    break
            if batches or signals:
                _slog.warning(
                    "runner_fact_shutdown_flush_incomplete",
                    pending_batches=batches,
                    pending_signals=signals,
                )
        except Exception as exc:  # noqa: BLE001 - durable rows remain for restart
            log.warning(
                "runner_fact_shutdown_flush_failed",
                extra={"error_type": type(exc).__name__},
            )
    finally:
        try:
            await fact_publisher.close()  # type: ignore[attr-defined]
        finally:
            await asyncio.gather(
                *(client.close() for client in clients.values()),  # type: ignore[attr-defined]
                return_exceptions=True,
            )


def _transport_profile_for_mode(
    args: argparse.Namespace,
    credential: object,
) -> RunnerNatsConnectionProfile:
    trading_mode = credential.trading_mode  # type: ignore[attr-defined]
    domain = runner_nats_transport_domain(trading_mode)
    prefix = "nats_live" if domain == "live" else "nats_sim"
    nats_url = str(getattr(args, f"{prefix}_url", "")).strip()
    server_name = str(getattr(args, f"{prefix}_server_name", "")).strip()
    issuer_public_key = str(getattr(args, f"{prefix}_issuer_public_key", "")).strip()
    if not nats_url or not server_name or not issuer_public_key:
        raise RunnerNatsTransportError(
            f"{domain.upper()} NATS endpoint, server name and issuer pin are required"
        )
    return RunnerNatsTransportConnectionProfile(
        credential=credential,  # type: ignore[arg-type]
        nats_url=nats_url,
        ca_path=getattr(args, f"{prefix}_ca"),
        server_name=server_name,
        pinned_issuer_public_key=issuer_public_key,
    )


async def _publish_runtime_readiness(
    stop: asyncio.Event,
    *,
    readiness: ReadinessFile,
    live_admission: LiveAdmission,
    fact_outbox: RunnerFactOutbox,
    clients: dict[str, CrucibleNatsClient],
    transport_profiles: Mapping[str, RunnerNatsConnectionProfile],
    fact_publisher: RunnerFactJetStreamPublisher,
    control: RunnerControlConsumerV1 | None,
    artifact_cache_dir: Path,
    artifact_activation_dir: Path,
    artifact_quarantine_dir: Path,
    interval_seconds: float = 10.0,
    account_health: AccountVerificationHealth | None = None,
    fact_production: RunnerFactProductionLoop | None = None,
) -> None:
    """Refresh one fail-closed operational projection from owner state."""

    unheard = False
    while not stop.is_set():
        environment = await asyncio.to_thread(
            _collect_runtime_environment_metrics,
            artifact_cache_dir=artifact_cache_dir,
            artifact_activation_dir=artifact_activation_dir,
            artifact_quarantine_dir=artifact_quarantine_dir,
            transport_profiles=transport_profiles,
        )
        metrics = await fact_outbox.runtime_metrics(environment=environment)
        transport_modes = {
            mode: client.is_connected and fact_publisher.is_mode_connected(mode)
            for mode, client in clients.items()
        }
        commands = control.commands() if control is not None else None
        readiness.mark_ready(
            strategy_id=None,
            nats_connected=bool(transport_modes) and all(transport_modes.values()),
            deployment_subscription=control is not None and control.bound,
            commands=commands,
            account_verification=account_health.report() if account_health else None,
            wallet_readings=fact_production.wallet_readings() if fact_production else None,
            transport_modes=transport_modes,
            runtime_metrics=metrics.to_dict(),
            **live_admission.health(),
        )
        if commands is not None:
            overdue = commands_overdue({"commands": commands})
            if overdue and not unheard:
                _slog.error("runner_commands_unheard", **commands)
            elif unheard and not overdue:
                _slog.info("runner_commands_heard_again")
            unheard = overdue
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
        except TimeoutError:
            pass


async def _run_external_source_subscription(
    stop: asyncio.Event,
    *,
    options: object,
    tenant_id: str,
    runner_id: UUID,
    host: object,
) -> None:
    """Keep optional source failures outside the authoritative signed lane."""
    from custos.engines.nautilus.external_source_runner_runtime import ExternalSourceRunnerRuntime

    def report(state: str, reason: str | None) -> None:
        fields = {
            "deployment_instance_id": str(options.instance_id),  # type: ignore[attr-defined]
        }
        if state == "fault":
            _slog.warning("external_source_subscription_fault", reason_code=reason, **fields)
        elif state == "active":
            _slog.info("external_source_subscription_active", **fields)
        else:
            _slog.info("external_source_subscription_waiting", reason_code=reason, **fields)

    await ExternalSourceRunnerRuntime(
        options=options,
        tenant_id=tenant_id,
        runner_id=runner_id,
        host=host,
        report=report,
    ).run(stop)


def _collect_runtime_environment_metrics(
    *,
    artifact_cache_dir: Path,
    artifact_activation_dir: Path,
    artifact_quarantine_dir: Path,
    transport_profiles: Mapping[str, RunnerNatsConnectionProfile],
    now: datetime | None = None,
) -> RunnerRuntimeEnvironmentMetricsV1:
    """Collect non-authoritative runtime observations without following symlinks."""

    observed_at = (now or datetime.now(UTC)).astimezone(UTC)
    production_authorities = 0
    invalid_authorities = 0
    expiry_seconds: list[float] = []
    for profile in transport_profiles.values():
        credential = getattr(profile, "credential", None)
        if credential is None:
            continue
        production_authorities += 1
        authority_invalid = False
        expires_at = getattr(credential, "expires_at", None)
        if isinstance(expires_at, datetime) and expires_at.tzinfo is not None:
            expiry_seconds.append((expires_at.astimezone(UTC) - observed_at).total_seconds())
        else:
            authority_invalid = True
        try:
            profile.assert_active()
        except RunnerNatsTransportError:
            authority_invalid = True
        if authority_invalid:
            invalid_authorities += 1

    failed_activations = _direct_child_directory_count(
        artifact_activation_dir,
        required_prefix="activation-failed-",
    )
    return RunnerRuntimeEnvironmentMetricsV1(
        artifact_cache_bytes=_directory_bytes(artifact_cache_dir),
        artifact_activation_bytes=_directory_bytes(artifact_activation_dir),
        active_artifacts=_direct_child_directory_count(
            artifact_activation_dir,
            excluded_prefix="activation-failed-",
        ),
        quarantined_artifacts=(
            _direct_child_directory_count(artifact_quarantine_dir) + failed_activations
        ),
        transport_authorities=production_authorities,
        invalid_transport_authorities=invalid_authorities,
        next_transport_expiry_seconds=min(expiry_seconds) if expiry_seconds else None,
    )


def _directory_bytes(root: Path) -> int:
    if not root.exists():
        return 0
    total = 0
    pending = [root]
    while pending:
        current = pending.pop()
        try:
            entries = tuple(os.scandir(current))
        except FileNotFoundError:
            continue
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                pending.append(Path(entry.path))
            elif entry.is_file(follow_symlinks=False):
                try:
                    total += entry.stat(follow_symlinks=False).st_size
                except FileNotFoundError:
                    continue
    return total


def _direct_child_directory_count(
    root: Path,
    *,
    required_prefix: str | None = None,
    excluded_prefix: str | None = None,
) -> int:
    if not root.exists():
        return 0
    count = 0
    try:
        entries = tuple(os.scandir(root))
    except FileNotFoundError:
        return 0
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            continue
        if required_prefix is not None and not entry.name.startswith(required_prefix):
            continue
        if excluded_prefix is not None and entry.name.startswith(excluded_prefix):
            continue
        count += 1
    return count


def _require_source_runner_lane(args: argparse.Namespace) -> None:
    if getattr(args, "source_runner_options", None) is None:
        return
    if (
        not args.reconcile
        or not args.enabled_modes
        or "live" in args.enabled_modes
        or args.engine != "nautilus"
        or getattr(args, "development_local_nats_url", "")
    ):
        raise RuntimeError("external source requires the signed non-live Nautilus lane")


async def _review_accounts(args: argparse.Namespace, fence) -> int:
    """Only observe explicitly assigned accounts. Never start recovery or execution."""
    from dataclasses import replace

    from custos.cli.subcommands.platform_storage import bind_existing_store
    from custos.core.account_verification import configured_verifier
    from custos.core.capital_recovery import configured_worker

    root = args.production_state_root
    directory = root / "state" / "account-verification"
    if (
        not args.runtime_admission
        or not args.runtime_admission.decision.accepted
        or os.environ.get("CUSTOS_ACCOUNT_VERIFICATION_DIR") != str(directory)
        or os.environ.get("CUSTOS_ORDER_PROBE_ENABLED", "0") != "0"
    ):
        raise RuntimeError("account review requires an admitted node with order probes off")
    bind_existing_store(root, require_retired=True)
    metadata = RunnerToml.read(args.runner_toml_path)
    key = MachineCredentialVault(args.machine_vault).load()
    key.assert_binding(metadata)
    client = MachineCredentialHttpClient(metadata.backend_url, key)
    client.verify_active(require_live=True)
    capability = RunnerCapabilityReceipt.load(args.runner_capability)
    if (
        not capability.scope_bindings
        or capability.public_key_digest != hashlib.sha256(key.public_key_bytes).hexdigest()
    ):
        raise RuntimeError("account review requires a bound capability")
    observed = await asyncio.to_thread(observe_runtime_identity, os.environ)
    admission = _bind_live_admission(args, args.runtime_admission, capability, observed)
    if not admission.decision.accepted:
        raise RuntimeError("runtime not admitted for account review")
    verifier = configured_verifier(
        directory=directory, client=client, vault=_build_vault(args), capability=capability
    )
    worker = replace(configured_worker(verifier, capability), execution_fence=fence)
    stop = asyncio.Event()
    while not stop.is_set():
        if await admission.restart_refusal() is not None:
            raise RuntimeError("account review admission no longer valid")
        await asyncio.to_thread(bind_existing_store, root, require_retired=True)
        await asyncio.to_thread(worker.poll, stop)
        await asyncio.sleep(5)
    return 0


async def run_daemon(args: argparse.Namespace) -> int:
    """Start signed-command reconciliation and signed RunnerFact publication.

    Interrupted probes get a local reconciliation pass before remote
    admission. New attempts require the separate supervised live lane.
    """
    from custos.core.runtime_admission import admit

    terminate = asyncio.Event()
    while not terminate.is_set():
        reload_scope = asyncio.Event()
        await _run_session(args, terminate, reload_scope)
        if terminate.is_set() or not reload_scope.is_set():
            break
        # Only the dedicated, unbound session requests a reload. Tear down
        # its process fence and consumers before reopening with the new key scope.
        args.runtime_admission = await asyncio.to_thread(
            admit, args.runtime_admission.inputs, args.production_state_root
        )
        if not args.runtime_admission.decision.accepted:
            raise RuntimeError("live scope reload refused by runtime admission")
    return 0


async def _run_session(
    args: argparse.Namespace, terminate: asyncio.Event, reload_scope: asyncio.Event
) -> None:
    _require_source_runner_lane(args)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args.ready_file.expanduser().resolve().unlink(missing_ok=True)
    admission = getattr(args, "runtime_admission", None) or evaluate(AdmissionInputs(), None)
    metadata = RunnerToml.read(args.runner_toml_path)
    machine_credential = MachineCredentialVault(args.machine_vault).load()
    machine_credential.assert_binding(metadata)
    machine_client = MachineCredentialHttpClient(metadata.backend_url, machine_credential)
    require_live = "live" in args.enabled_modes
    verification_dir = os.environ.get("CUSTOS_ACCOUNT_VERIFICATION_DIR")
    probe_setting = os.environ.get("CUSTOS_ORDER_PROBE_ENABLED", "0")
    if probe_setting not in ("0", "1") or (
        probe_setting == "1"
        and (
            not verification_dir
            or not require_live
            or not args.reconcile
            or getattr(args, "engine", "nautilus") != "nautilus"
        )
    ):
        raise ValueError(
            "order probes require explicit live account verification and reconciliation"
        )
    verifier = None
    probe_capability = None
    if verification_dir and require_live:
        from custos.core.account_verification import configured_verifier
        from custos.core.probe_supervisor import has_probe_history, recover_before_connect

        probe_capability = RunnerCapabilityReceipt.load(args.runner_capability)
        verifier = configured_verifier(
            directory=Path(verification_dir),
            client=machine_client,
            vault=_build_vault(args),
            capability=probe_capability,
        )
        if has_probe_history(verifier.database):
            # This is intentionally before remote credential and transport
            # checks. A control outage must not leave a resting probe untouched.
            early_registry = await asyncio.to_thread(PlatformProcessRegistry.open_machine_authority)
            if early_registry is None:
                raise RuntimeError("platform registry required to recover probe state")
            try:
                recovery = asyncio.create_task(
                    asyncio.to_thread(recover_before_connect, verifier, early_registry)
                )
                try:
                    if not await asyncio.shield(recovery):
                        log.error("order_probe_cancellation_pending")
                except asyncio.CancelledError:
                    # A worker thread can still own these descriptors.
                    await asyncio.shield(recovery)
                    raise
            finally:
                early_registry.close()
    if verifier is not None and args.reconcile and getattr(args, "production_state_root", None):
        from custos.cli.subcommands.platform_storage import bind_existing_store

        root = Path(args.production_state_root)
        if Path(verification_dir) != root / "state" / "account-verification":
            raise RuntimeError("managed account verification must use the registered state root")
        await asyncio.to_thread(bind_existing_store, root)
    if require_live:
        machine_client.verify_active(require_live=True)
        from custos.cli.subcommands.publish_capability import confirm_pending_live, pending_path

        capability_path = Path(args.runner_capability)
        if os.path.lexists(pending_path(capability_path)) and not (
            probe_capability is not None
            and not probe_capability.scope_bindings
            and args.reconcile
            and tuple(args.enabled_modes) == ("live",)
        ):
            probe_capability = await asyncio.to_thread(
                confirm_pending_live,
                capability_path,
                args.tenant_id,
                UUID(args.runner_id),
                machine_client,
                RunnerFactIdentity.from_private_bytes(
                    machine_credential.private_key_bytes, machine_credential.machine_key_id
                ),
            )
            if verification_dir:
                verifier = configured_verifier(
                    directory=Path(verification_dir),
                    client=machine_client,
                    vault=_build_vault(args),
                    capability=probe_capability,
                )
    else:
        machine_client.verify_active()
    development_local_nats_url = str(getattr(args, "development_local_nats_url", "")).strip()
    if development_local_nats_url:
        if tuple(args.enabled_modes) != ("sandbox",):
            raise RunnerNatsTransportError(
                "development local NATS requires exactly one sandbox mode session"
            )
        if any(
            str(getattr(args, field, "")).strip()
            for field in (
                "nats_sim_url",
                "nats_sim_server_name",
                "nats_sim_issuer_public_key",
                "nats_live_url",
                "nats_live_server_name",
                "nats_live_issuer_public_key",
            )
        ):
            raise RunnerNatsTransportError(
                "development local NATS cannot be combined with production endpoints"
            )
        transport_profiles: dict[str, RunnerNatsConnectionProfile] = {
            "sandbox": DevelopmentLocalNatsConnectionProfile(
                tenant_id=args.tenant_id,
                runner_id=UUID(args.runner_id),
                nats_url=development_local_nats_url,
            )
        }
        log.warning(
            "development_local_nats_enabled",
            extra={"trading_mode": "sandbox", "promotable": False},
        )
    else:
        transport_set = RunnerNatsTransportSet.load(
            args.nats_transport_vault_dir,
            args.enabled_modes,
        )
        transport_profiles = {
            mode: _transport_profile_for_mode(args, transport_set.active(mode))
            for mode in args.enabled_modes
        }
    identity = RunnerFactIdentity.from_private_bytes(
        machine_credential.private_key_bytes,
        machine_credential.machine_key_id,
    )
    capability = probe_capability or RunnerCapabilityReceipt.load(args.runner_capability)
    runner_id = UUID(args.runner_id)
    if capability.tenant_id != args.tenant_id or capability.runner_id != runner_id:
        raise RuntimeError("Runner capability receipt identity does not match runner.toml")
    if capability.key_id != identity.key_id:
        raise RuntimeError("Runner capability receipt key_id does not match local identity")
    public_key_digest = hashlib.sha256(identity.public_key_bytes).hexdigest()
    if capability.public_key_digest != public_key_digest:
        raise RuntimeError("Runner capability receipt public key does not match local identity")
    if capability.binding_status != "validated":
        raise RuntimeError(
            "Runner capability bindings are not validated; restart after projection completes"
        )
    _require_opening_release_transport(capability, transport_profiles)
    observed_runtime = await asyncio.to_thread(observe_runtime_identity, os.environ)
    live_admission = _bind_live_admission(args, admission, capability, observed_runtime)
    from custos.core.native_runtime_bundle import (
        NativeRuntimeBundleError,
        measure_candidate_native_bundle,
        require_papertrade_cash_measurement,
    )

    native_bundle = getattr(args, "native_runtime_bundle", None)
    if native_bundle is not None and getattr(args, "engine", "nautilus") != "nautilus":
        raise NativeRuntimeBundleError("a native runtime bundle requires the native host")
    native_runtime_artifact_identity = await measure_candidate_native_bundle(native_bundle)
    require_papertrade_cash_measurement(
        capability.capability_manifest, native_runtime_artifact_identity
    )
    fact_outbox = RunnerFactOutbox(args.runner_fact_outbox)
    fact_publisher = RunnerFactJetStreamPublisher(
        connection_profiles=transport_profiles,
        outbox=fact_outbox,
        runner_id=runner_id,
        authority_guard=machine_credential.assert_active,
    )
    clients = {
        mode: CrucibleNatsClient(
            connection_profile=profile,
            tenant_id=args.tenant_id,
            runner_id=args.runner_id,
            machine_credential=machine_credential,
        )
        for mode, profile in transport_profiles.items()
    }
    readiness = ReadinessFile(
        args.ready_file,
        tenant_id=args.tenant_id,
        runner_id=args.runner_id,
        credential_id=str(machine_credential.credential_id),
        credential_version=machine_credential.credential_version,
        credential_valid_until=metadata.credential_valid_until,
        machine_key_id=machine_credential.machine_key_id,
    )
    readiness.clear()
    await asyncio.gather(
        *(client.connect() for client in clients.values()),
        *(fact_publisher.connect(mode) for mode in clients),
    )
    log.info(
        "runner_started",
        extra={"tenant_id": args.tenant_id, "runner_id": args.runner_id},
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def request_shutdown() -> None:
        terminate.set()
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, request_shutdown)
    if terminate.is_set():
        stop.set()

    tasks: list[asyncio.Task] = []
    host: object | None = None
    command_runtime: RunnerCommandRuntimeCoordinator | None = None
    platform_registry: PlatformProcessRegistry | None = None
    state_store: RunnerStateStore | None = None
    local_control: RunnerControlServer | None = None
    try:
        tasks.append(
            asyncio.create_task(
                _watch_machine_authority(
                    stop,
                    backend_url=metadata.backend_url,
                    machine_credential=machine_credential,
                    require_live=require_live,
                ),
                name="runner-machine-authority-watch",
            )
        )
        tasks.append(
            asyncio.create_task(
                _watch_nats_transport_authority(stop, transport_profiles),
                name="runner-nats-transport-authority-watch",
            )
        )
        tasks.append(
            asyncio.create_task(
                fact_publisher.run(stop),
                name="crucible-runner-fact-publisher",
            )
        )
        control_consumer = None
        fact_production = None
        if args.reconcile:
            key_id = str(args.crucible_domain_key_id).strip()
            if not key_id:
                raise ValueError("Crucible domain key id is required for reconciliation")
            domain_public_key = _load_ed25519_public_key(
                args.crucible_domain_public_key,
                label="Crucible domain public key",
            )
            if verifier is not None:
                verifier.require_control_key(key_id, domain_public_key.public_bytes_raw())
            signature_keys = {key_id: domain_public_key}
            delivery_policy = CommandDeliveryPolicy()
            command_authenticator = CrucibleRunnerCommandAuthenticator(
                expected_tenant_id=args.tenant_id,
                expected_runner_id=runner_id,
                allowed_trading_modes=frozenset(args.enabled_modes),
                signature_keys=signature_keys,
            )
            state_store = RunnerStateStore(
                outbox=fact_outbox,
                identity=identity,
                tenant_id=args.tenant_id,
                runner_id=runner_id,
                authority_resolver=lambda verified: _runner_fact_authority(capability, verified),
                terminal_valuation=_terminal_valuation_settings(capability),
            )
            policy_authenticator = CrucibleRunnerSafetyPolicyAuthenticator(
                expected_tenant_id=args.tenant_id,
                expected_runner_id=runner_id,
                allowed_trading_modes=frozenset(args.enabled_modes),
                signature_keys=signature_keys,
            )
            await _synchronize_runner_safety_policies(
                authority=RunnerSafetyPolicyAuthorityClient(
                    metadata.backend_url,
                    machine_credential,
                    policy_authenticator,
                ),
                state_store=state_store,
                trading_modes=list(args.enabled_modes),
            )
            intake = CommandIntakeCoordinator(
                authenticator=command_authenticator,
                durability=state_store,
                policy=delivery_policy,
            )
            fact_emitter = RunnerFactEmitter(
                fact_outbox,
                identity,
                machine_credential.assert_active,
            )
            safety_policy_resolver = DurableRunnerSafetyPolicyResolver(state_store)
            runner_safety_boundaries: dict[str, RunnerReservationBoundary] = {}
            platform_process_fence = None
            if getattr(args, "engine", "nautilus") == "nautilus":
                platform_registry = await asyncio.to_thread(
                    PlatformProcessRegistry.open_machine_authority
                )
                if verifier is not None and getattr(args, "production_state_root", None):
                    if platform_registry is None:
                        raise PlatformFenceError("platform_registry_unavailable")
                    await asyncio.to_thread(platform_registry.require_registered_store, state_store)
                if platform_registry is not None:
                    from custos.engines.nautilus.platform_account_identity import (
                        PlatformExecutionProcessFence,
                    )

                    platform_process_fence = PlatformExecutionProcessFence(
                        platform_registry, state_store
                    )
            ledger_credential_resolver = VaultRunnerCredentialResolverV1(
                _build_vault(args), managed_live=verifier.vault if verifier is not None else None
            )
            material_authority = RunnerMaterialAuthorityClient(
                metadata.backend_url,
                machine_credential,
            )
            host, lifecycle = _compose_host_and_lifecycle(
                args,
                environ=os.environ,
                material_authority=material_authority,
                live_admission=live_admission,
                state_store=state_store,
                native_runtime_artifact_identity=native_runtime_artifact_identity,
                fact_emitter=fact_emitter,
                capability_receipt=capability,
                platform_process_fence=platform_process_fence,
                ledger_credential_resolver=ledger_credential_resolver,
                papertrade_stop_credential_resolver=ledger_credential_resolver,
                runner_safety_boundary_factory=_build_runner_safety_boundary_factory(
                    state_store=state_store,
                    safety_policy_resolver=safety_policy_resolver,
                    boundaries=runner_safety_boundaries,
                ),
            )
            # A stop whose node was still being reaped when the last process ended
            # is settled before any command is taken: that node ended with its process.
            await lifecycle.recover_pending_stops()
            development_runtime = DevelopmentStrategyArtifactRuntimeV1(
                state=state_store,
                material_resolver=material_authority,
                config=DevelopmentArtifactRuntimeConfigV1(
                    artifact_root=args.development_artifact_root.expanduser().resolve(),
                    quarantine_parent=args.artifact_quarantine_dir.expanduser().resolve(),
                    activation_parent=args.artifact_activation_dir.expanduser().resolve(),
                    archive_limits=ArchiveLimitsV1(),
                    accepted_producers=frozenset(
                        getattr(args, "development_producer_repositories", ())
                    ),
                ),
            )
            release_resolver, strategy_artifact_runtime = _build_strategy_release_runtime(
                args=args,
                state_store=state_store,
                material_authority=material_authority,
            )
            from custos.engines.nautilus.platform_account_identity import (
                verify_production_papertrade_opening,
            )

            command_runtime = RunnerCommandRuntimeCoordinator(
                intake=intake,
                durability=state_store,
                release_resolver=release_resolver,
                artifact_runtime=strategy_artifact_runtime,
                development_artifact_runtime=development_runtime,
                entry_point_loader=NautilusRuntimeEntryPointLoaderV1(),
                credential_resolver=ledger_credential_resolver,
                engine_lifecycle=lifecycle,
                delivery_policy=delivery_policy,
                capability_binding=lambda verified: runner_command_binding_gap(
                    capability, verified
                ),
                node_capacity=_engine_node_capacity(getattr(args, "engine", "nautilus"), host),
                papertrade_opening_verifier=partial(
                    verify_production_papertrade_opening, state_store
                ),
            )
            live_admission.alarms.sign = partial(
                _sign_admission_event,
                RunnerRuntimeLogEmitter(
                    emitter=fact_emitter, capability=capability, redactor=RuntimeLogRedactor()
                ),
                partial(_runner_fact_authority, capability),
                command_runtime.supervised_live_commands,
            )
            tasks.append(
                asyncio.create_task(live_admission.watch(stop), name="runner-live-admission-watch")
            )
            manifest = capability.capability_manifest
            opening_release_observer = None
            if _advertises_opening_release(capability):
                opening_release_observer = partial(
                    observe_pending_opening_release,
                    host=host,
                    state_store=state_store,
                    authenticator=command_authenticator,
                    manifest=manifest,
                )
            fact_production = RunnerFactProductionLoop(
                host=host,
                emitter=fact_emitter,
                snapshot_interval_secs=args.runner_fact_snapshot_interval_secs,
                period_secs=args.runner_fact_period_secs,
                period_retry_secs=args.runner_fact_period_retry_secs,
                opening_release_observer=opening_release_observer,
                progress=state_store,
            )
            tasks.extend(
                (
                    asyncio.create_task(
                        command_runtime.run_engine_supervision(stop),
                        name="runner-engine-terminal-supervision",
                    ),
                    asyncio.create_task(
                        fact_production.run_observability(stop),
                        name="runner-fact-observability",
                    ),
                    asyncio.create_task(
                        fact_production.run_periods(stop),
                        name="runner-fact-periods",
                    ),
                    asyncio.create_task(
                        fact_production.run_wallet_watch(stop),
                        name="runner-wallet-watch",
                    ),
                    asyncio.create_task(
                        _run_signed_safety_supervision(
                            stop,
                            host=host,
                            boundaries=runner_safety_boundaries,
                            interval_secs=args.runner_fact_snapshot_interval_secs,
                        ),
                        name="runner-signed-safety-supervision",
                    ),
                )
            )
            runtime_logs = RunnerRuntimeLogEmitter(
                emitter=fact_emitter, capability=capability, redactor=RuntimeLogRedactor()
            )
            policy_reporter = RunnerSafetyPolicyReporter(
                deployments=host.runner_fact_deployments,
                logs=runtime_logs,
                policies=state_store,
            )
            tasks.append(
                asyncio.create_task(
                    _run_fill_cap_reports(
                        stop,
                        reporter=RunnerFillCapReporter(
                            deployments=host.runner_fact_deployments,
                            logs=runtime_logs,
                            latches=state_store,
                        ),
                        interval_secs=args.runner_fact_snapshot_interval_secs,
                    ),
                    name="runner-fill-cap-reports",
                )
            )
            tasks.append(
                asyncio.create_task(
                    _run_safety_policy_reports(
                        stop,
                        reporter=policy_reporter,
                        interval_secs=args.runner_fact_snapshot_interval_secs,
                    ),
                    name="runner-safety-policy-reports",
                )
            )
            local_control = await _start_local_control(
                tasks=tasks,
                stop=stop,
                state_path=args.runner_fact_outbox,
                command_runtime=command_runtime,
                host=host,
                state_store=state_store,
                capability=capability,
                fact_emitter=fact_emitter,
                position_takeover=lifecycle.position_takeover,
                live_admission=live_admission,
            )
            control_consumer = RunnerControlConsumerV1(
                command_runtime=command_runtime,
                policy_authenticator=policy_authenticator,
                state_store=state_store,
                opening_release_authenticator=command_authenticator,
                on_policy_committed=_build_policy_renewal_notifier(
                    boundaries=runner_safety_boundaries,
                    safety_policy_resolver=safety_policy_resolver,
                ),
                policy_reporter=policy_reporter,
            )
            tasks.extend(
                await _start_command_intake(
                    state_store=state_store,
                    command_runtime=command_runtime,
                    capability=capability,
                    control_consumer=control_consumer,
                    clients=clients,
                    enabled_modes=args.enabled_modes,
                    stop=stop,
                )
            )
            tasks.append(
                asyncio.create_task(
                    CommandChannelReporter(
                        control=control_consumer,
                        clients=clients,
                        deployments=host.runner_fact_deployments,
                        logs=runtime_logs,
                    ).run(stop),
                    name="runner-command-channel-reports",
                )
            )
            source_options = getattr(args, "source_runner_options", None)
            if source_options is not None:
                if not callable(getattr(host, "external_source_runtime_scope", None)):
                    raise RuntimeError("external source requires an admitted Nautilus host")
                tasks.append(
                    asyncio.create_task(
                        _run_external_source_subscription(
                            stop,
                            options=source_options,
                            tenant_id=args.tenant_id,
                            runner_id=runner_id,
                            host=host,
                        ),
                        name="runner-external-source-subscription",
                    )
                )
        tasks.append(
            asyncio.create_task(
                _publish_runtime_readiness(
                    stop,
                    readiness=readiness,
                    live_admission=live_admission,
                    fact_outbox=fact_outbox,
                    clients=clients,
                    transport_profiles=transport_profiles,
                    fact_publisher=fact_publisher,
                    control=control_consumer,
                    account_health=verifier.health if verifier is not None else None,
                    fact_production=fact_production,
                    artifact_cache_dir=args.artifact_cache_dir.expanduser().resolve(),
                    artifact_activation_dir=args.artifact_activation_dir.expanduser().resolve(),
                    artifact_quarantine_dir=args.artifact_quarantine_dir.expanduser().resolve(),
                ),
                name="runner-runtime-readiness",
            )
        )

        if verifier is not None:
            from custos.core.probe_supervisor import configured_supervisor

            supervisor = configured_supervisor(
                verifier,
                enabled=probe_setting == "1",
                registry=platform_registry,
                store=state_store,
                admission=live_admission,
                stop=stop,
            )
            if supervisor is not None:
                tasks.append(asyncio.create_task(supervisor.run(), name="runner-order-probes"))
            tasks.append(
                asyncio.create_task(verifier.run(stop), name="runner-account-verification")
            )
            if (
                args.reconcile
                and tuple(args.enabled_modes) == ("live",)
                and args.engine == "nautilus"
                and capability.scope_bindings
                and getattr(args, "production_state_root", None) is not None
                and live_admission.decision.accepted
            ):
                from custos.core.capital_recovery import configured_worker

                tasks.append(
                    asyncio.create_task(
                        configured_worker(verifier, capability).run(stop),
                        name="runner-capital-recovery",
                    )
                )
            if (
                args.reconcile
                and tuple(args.enabled_modes) == ("live",)
                and args.engine == "nautilus"
                and not capability.scope_bindings
                and getattr(args, "production_state_root", None) is not None
                and live_admission.decision.accepted
            ):
                from custos.cli.live_preparation import LocalBinding, watch

                tasks.append(
                    asyncio.create_task(
                        watch(
                            Path(args.runner_capability),
                            capability,
                            machine_client,
                            identity,
                            live_admission,
                            stop,
                            reload_scope,
                            LocalBinding(
                                verifier.scope_id, UUID(verifier.registered.engine_binding_id)
                            ),
                        ),
                        name="runner-live-preparation",
                    )
                )
        await _supervise_long_running_tasks(tasks, stop)
    finally:
        readiness.clear()
        await _close_local_control(local_control)
        await _shutdown_in_order(
            stop=stop,
            tasks=tasks,
            host=host,
            fact_outbox=fact_outbox,
            fact_publisher=fact_publisher,
            clients=clients,
            command_runtime=command_runtime,
        )
        if platform_registry is not None:
            try:
                platform_registry.close()
            except PlatformFenceError as error:
                _slog.warning("platform_process_registry_retained", reason_code=error.reason_code)
        log.info("runner_stopped")
