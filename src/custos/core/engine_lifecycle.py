"""Typed engine readiness, restart and terminal supervision over the RunnerFact store."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Literal, Protocol
from uuid import UUID

from custos.artifacts.runtime import ArtifactRuntimeCapabilityV1
from custos.core.engine_protocol import (
    ActivatedEngineArtifactV1,
    EngineDependencyUnavailable,
    EngineDeploymentRefused,
    EngineFlattenNotAdmitted,
    EngineFlattenUnfinished,
    EngineLifecycleAuthority,
    EngineNodeCapacity,
    EngineReadyReceipt,
    EngineStartEquity,
    EngineStopBoundary,
    EngineStopUnprotected,
    EngineTerminalEvent,
    ExecutionEngineProtocol,
)
from custos.core.live_admission import Entry, LiveAdmission, not_admitted
from custos.core.log import get_logger
from custos.core.runner_command_intake import CommandDeliveryPolicy, VerifiedRunnerCommand
from custos.core.runner_fact import (
    CommandOutcomeCommitResult,
    EngineLifecycleDurableState,
    PendingStopReap,
    RunnerStateSupersededError,
)
from custos.core.runtime_log_fact import RuntimeLogFactError, RuntimeLogRedactor

log = get_logger("custos.engine-lifecycle")


# Said with every failed attempt to start a kept or crashed deployment again.
UNWATCHED_AFTER_LAST_ATTEMPT = (
    "if the last attempt fails, this deployment is not started again and nothing on this "
    "runner watches any position or order it has at the venue"
)


def report_left_unwatched(logger: Any, verified: Any, reason_code: str) -> None:
    """Say that a deployment is given up: what it has at the venue is on its own now."""

    logger.error(
        "deployment_given_up_positions_unwatched",
        deployment_instance_id=str(verified.command.deployment_instance_id),
        generation=verified.command.generation,
        reason_code=reason_code,
        action=(
            "check the venue now for open positions and orders of this deployment and handle "
            "them there: nothing on this runner watches them, and it is not started again"
        ),
    )


class EngineLifecycleError(RuntimeError):
    """Base error for the corrected engine lifecycle adapter."""


class EngineLifecycleBlocked(EngineLifecycleError):
    """A required artifact or mode capability is not authorized."""


class EngineLifecycleQuarantined(EngineLifecycleError):
    """The durable restart budget is exhausted or a terminal event is final."""


_CLOSED_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _closed_reason(value: object) -> str:
    # A check's reason code is committed with the outcome; only a closed code is.
    if isinstance(value, str) and _CLOSED_CODE.fullmatch(value):
        return value
    return "venue_credential_reason_invalid"


@dataclass(frozen=True, slots=True)
class _ClosedReasonCode:
    # The runner command classifier renders ``error.code.value`` into the reason
    # code it commits, as it does for every other closed-code error.
    value: str


class EngineLifecycleRefused(EngineLifecycleError):
    """A start refused for good: a decision about the command, not a passing condition.

    The runner command classifier commits it as a final refusal with the reason
    code ``<refusal_kind>:<code>`` and never retries it. Both parts are closed
    codes, so a refusal carries no free text into what is signed; the message is
    the reason code alone. ``refusal_kind`` names the gate that refused, for
    example ``venue_credential_rejected``.
    """

    def __init__(self, refusal_kind: str, code: str) -> None:
        for part in (refusal_kind, code):
            if not isinstance(part, str) or not _CLOSED_CODE.fullmatch(part):
                raise ValueError("a final refusal takes closed lowercase codes only")
        super().__init__(f"{refusal_kind}:{code}")
        self.refusal_kind = refusal_kind
        self.code = _ClosedReasonCode(code)

    @property
    def reason_code(self) -> str:
        return f"{self.refusal_kind}:{self.code.value}"


def takes_a_position_over(runtime_spec: Mapping[str, Any], trading_mode: str) -> bool:
    """Whether a restart of this deployment has to prove the account it goes on with."""

    return runtime_spec.get("connector") == "binance_perpetual" and trading_mode in {
        "testnet",
        "live",
    }


class LiveTakeoverRefused(EngineLifecycleRefused):
    """A deployment that was already trading may not go on. Its position is left as it is."""

    def __init__(self, code: str) -> None:
        super().__init__("live_takeover_refused", code)


class LiveAdmissionRefused(EngineLifecycleRefused):
    """The runtime is not admitted for live, or not any more. Nothing was started."""

    def __init__(self, code: str) -> None:
        super().__init__("live_admission_refused", code)


class LiveTakeoverUnavailable(EngineLifecycleBlocked):
    """The account could not be read, or kept changing. Nothing was written; ask again."""

    def __init__(self, code: str, retry_after_secs: float | None = None) -> None:
        super().__init__(f"live takeover reading unavailable: {code}")
        self.code = _ClosedReasonCode(code)
        self.retry_after_secs = retry_after_secs


class PositionTakeover(Protocol):
    """Takes the position of a released deployment over, in this order.

    ``settle`` brings the runner's books up to the account before the engine starts,
    ``begin`` signs that it starts, ``confirm`` compares the running engine with both and
    continues the opening release, and ``finish`` lets the engine trade once it is recorded.
    """

    async def settle(
        self, *, verified: Any, runtime_spec: Mapping[str, Any], credential: Mapping[str, Any]
    ) -> Any: ...

    async def begin(self, *, verified: Any, restart_count: int) -> None: ...

    async def confirm(
        self, *, verified: Any, runtime_spec: Mapping[str, Any], credential: Mapping[str, Any]
    ) -> None: ...

    async def finish(self, *, verified: Any) -> None: ...

    async def differences(
        self, *, verified: Any, runtime_spec: Mapping[str, Any], credential: Mapping[str, Any]
    ) -> tuple[str, ...]: ...


@dataclass(frozen=True, slots=True)
class VenueCredentialRestrictions:
    """What the venue's reading of a credential's restrictions came to.

    ``verified``: the venue was asked and the answer passed its closed judgement.
    ``not_read``: no reading was taken for this connector and mode, so only the
    operator's declared scope stands; never presented as verified, and refused in
    live. ``not_applicable``: no reading is implemented for this venue yet; the
    declared scope alone admits it.
    """

    status: Literal["verified", "not_read", "not_applicable"]
    reason_code: str


class VenueCredentialRestrictionsError(RuntimeError):
    """The venue's reading refused a credential, or the reading could not be taken.

    ``violation`` is true when the answer settles the matter (an enabled
    permission, a key the venue rejects): the start is refused for good. It is
    false when the reading failed and may pass on a later attempt. The message is
    fixed text and the reason code only: it never carries the credential, a
    request URL or a venue response body.
    """

    def __init__(self, reason_code: str, *, violation: bool) -> None:
        super().__init__(f"venue credential restrictions refused: {reason_code}")
        self.reason_code = reason_code
        self.violation = violation


VenueCredentialRestrictionsCheck = Callable[
    [str, str, Mapping[str, Any]], Awaitable[VenueCredentialRestrictions]
]


# Compares the account the credential belongs to, as the venue names it, with the one
# the signed specification names. It returns when they are the same or the venue has
# no such reading, and raises VenueCredentialRestrictionsError otherwise.
VenueAccountIdentityCheck = Callable[[Mapping[str, Any], Mapping[str, Any]], Awaitable[None]]
_ACCOUNT_IDENTITY_CONNECTORS = frozenset({"binance", "binance_perpetual"})


class EngineLifecycleCredentialRejected(EngineLifecycleRefused):
    """The venue's reading, or its absence in live, refuses the start for good."""

    def __init__(self, code: str) -> None:
        super().__init__("venue_credential_rejected", code)


class EngineLifecycleCredentialUnavailable(EngineLifecycleBlocked):
    """The venue's reading of the credential could not be taken; the start may pass later."""

    def __init__(self, code: str) -> None:
        super().__init__(f"venue credential restrictions unavailable: {code}")
        self.code = _ClosedReasonCode(code)


class EngineStopIncomplete(EngineLifecycleBlocked):
    """A stop that did not finish within its bound; the command is tried again later.

    ``reason_code`` is ``node_still_reaping`` when the engine left a node that
    outlived its cancellation to a background reap, ``stop_timeout`` when the stop
    had not returned by ``refusal_stop_timeout_secs``, and ``node_still_held`` when
    a quarantine found the instance still holding the engine's node.
    ``cleanup_stop_failed`` means the host raised during cleanup, so the node's
    final state is unknown. ``flatten_unfinished`` means the node is gone and the
    flatten its stop declared was not confirmed before that: a position may be open
    at the venue. ``flatten_not_admitted`` means the node runs on: the order gate
    would have let no close out. ``position_unprotected`` means a stop that keeps the
    positions found them not covered by stops resting at the venue, or a run of the
    instance ended while its stop waited for that. ``cleanup`` marks the stop
    of a start that failed, as opposed to the stop a command asked for.
    """

    def __init__(
        self,
        reason_code: Literal[
            "node_still_reaping",
            "stop_timeout",
            "node_still_held",
            "cleanup_stop_failed",
            "flatten_unfinished",
            "flatten_not_admitted",
            "position_unprotected",
        ],
        *,
        cleanup: bool = False,
    ) -> None:
        super().__init__(f"engine stop incomplete: {reason_code}")
        self.reason_code = reason_code
        self.cleanup = cleanup
        self.code = _ClosedReasonCode(reason_code)


@dataclass(frozen=True, slots=True)
class EngineLifecycleConfig:
    # Nautilus owns a 60 second connection deadline by default.  Custos must
    # observe the engine's typed ready/failed result rather than cancel its
    # startup first and misclassify an in-progress connection as a restart.
    readiness_timeout_secs: float = 90.0
    restart_budget: int = 3
    restart_backoff_initial_secs: float = 1.0
    restart_backoff_max_secs: float = 30.0
    # How often, and how far apart, a crashed engine's restart retries a venue
    # credential reading that could not be taken: the attempts and back-off a
    # command delivery gets, so a restart tolerates a venue outage as long as a
    # first start does. These attempts do not spend the engine restart budget.
    credential_read_policy: CommandDeliveryPolicy = field(default_factory=CommandDeliveryPolicy)
    # The longest a stop a command waits for may take, shutdown policy included:
    # a signed stop, the stop before a refusal, and the stop of a pause, an archive or the
    # generation a replacement replaces. A stop past it counts as a failed stop
    # and the command is tried again later. NtTradingNodeHost's own bounds add up
    # to at most 160 seconds (a 120 second shutdown confirmation, 30 to stop, 10 to
    # reap).
    refusal_stop_timeout_secs: float = 180.0

    def __post_init__(self) -> None:
        if self.readiness_timeout_secs <= 0:
            raise ValueError("readiness timeout must be positive")
        if type(self.restart_budget) is not int or self.restart_budget < 0:
            raise ValueError("restart budget must be a non-negative integer")
        if self.restart_backoff_initial_secs <= 0:
            raise ValueError("restart backoff must be positive")
        if self.restart_backoff_max_secs < self.restart_backoff_initial_secs:
            raise ValueError("restart backoff maximum must not be smaller than its initial value")
        if self.refusal_stop_timeout_secs <= 0:
            raise ValueError("refusal stop timeout must be positive")


class EngineLifecycleStateStore(Protocol):
    async def load_engine_lifecycle_state(
        self, verified: VerifiedRunnerCommand
    ) -> EngineLifecycleDurableState: ...

    async def load_released_generation(self, deployment_instance_id: UUID) -> int | None: ...

    async def record_in_progress_lease(
        self,
        *,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        lease_until_ns: int,
    ) -> None: ...

    async def record_engine_restart(
        self,
        *,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        reason_code: str,
        lease_until_ns: int,
        runner_restarted: bool = False,
    ) -> int: ...

    async def commit_applied_and_enqueue_lifecycle(
        self,
        *,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        engine_handle: str | None,
        observed_status: str,
        artifact_activation_id: str | None = None,
        artifact_policy_id: str | None = None,
    ) -> CommandOutcomeCommitResult: ...

    async def commit_recovered_engine_ready(
        self,
        *,
        verified: VerifiedRunnerCommand,
        engine_handle: str,
        observed_status: str,
        artifact_activation_id: str | None = None,
        artifact_policy_id: str | None = None,
    ) -> None: ...

    async def commit_verified_command_outcome_and_enqueue_fact(
        self,
        *,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        outcome: Literal["applied", "conflict", "stale", "retry_exhausted"],
        reason_code: str,
        engine_handle: str | None,
        observed_status: str,
        lifecycle_state: str,
        artifact_activation_id: str | None = None,
        artifact_policy_id: str | None = None,
    ) -> CommandOutcomeCommitResult: ...

    async def commit_stop_applied_and_enqueue_terminal(
        self,
        *,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        boundary: EngineStopBoundary,
        causes: frozenset[str],
    ) -> CommandOutcomeCommitResult: ...

    async def record_stop_pending_reap(
        self,
        *,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        stop_requested_at: datetime,
    ) -> None: ...

    async def list_pending_stop_reaps(self) -> tuple[PendingStopReap, ...]: ...


class EngineLifecycleSupervisor:
    """Apply one verified command without bypassing RunnerFact atomic lifecycle durability.

    The live engine lifecycle remains fail closed until every external capability
    receipt is present and the team daemon composition gate opens.
    """

    def __init__(
        self,
        *,
        engine: ExecutionEngineProtocol,
        state_store: EngineLifecycleStateStore,
        artifact_capability: ArtifactRuntimeCapabilityV1,
        config: EngineLifecycleConfig | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock_ns: Callable[[], int] = time.time_ns,
        venue_credential_restrictions: VenueCredentialRestrictionsCheck | None = None,
        venue_account_identity: VenueAccountIdentityCheck | None = None,
        live_admission: LiveAdmission | None = None,
        restart_refusal: Callable[[VerifiedRunnerCommand], Awaitable[str | None]] | None = None,
        position_takeover: PositionTakeover | None = None,
    ) -> None:
        self._engine = engine
        self._store = state_store
        self._artifact_capability = artifact_capability
        self._config = config or EngineLifecycleConfig()
        # Asks the venue itself which permissions a real-venue credential carries.
        # Without it a live start is refused: the operator's declared scope alone
        # does not admit live.
        self._venue_credential_restrictions = venue_credential_restrictions
        self._venue_account_identity = venue_account_identity
        # Without an admission every start of a live deployment is refused.
        self._live_admission = live_admission or not_admitted()
        self._restart_refusal = restart_refusal
        self._position_takeover = position_takeover
        self._sleep = sleep
        self._clock_ns = clock_ns
        # (instance, generation, fingerprint) -> a stop whose node already stopped
        # but whose commit failed. A redelivery commits it without stopping again.
        self._uncommitted_stops: dict[
            tuple[str, int, str], tuple[EngineStopBoundary, frozenset[str]]
        ] = {}
        # A signed host stop can finish after a delivery times out but before
        # its retry. The host forgets completed stops, so keep the original
        # result here until that exact command consumes it or is superseded.
        self._signed_stops: dict[str, tuple[int, str, asyncio.Task[EngineStopBoundary]]] = {}
        # Background commits for stops whose node outlived its cancellation.
        self._reaps: set[asyncio.Task[None]] = set()
        # Instances whose node this process has started. A node lives and dies with
        # its process, so one that is absent at a stop and was never started here
        # ended when an earlier process did.
        self._started_here: set[str] = set()
        # Instances this process has counted a restart of. What it counts afterwards are
        # the ends it sees itself; a command delivered again is not one of them.
        self._counted_here: set[str] = set()
        # instance -> (generation, fingerprint) of the replacement whose apply last
        # stopped the instance's earlier generation in this process.
        self._replaced_earlier: dict[str, tuple[int, str]] = {}

    async def apply(
        self,
        *,
        delivery_id: str,
        verified: Any,
        runtime_spec: dict[str, Any],
        credential: dict[str, Any],
        artifact: ActivatedEngineArtifactV1,
        artifact_policy_id: str | None = None,
        entry: Entry = "delivery",
    ) -> EngineReadyReceipt:
        authority = self._require_authorized_runtime(verified, runtime_spec, credential)
        artifact_activation_id = artifact.activation_id
        state = await self._store.load_engine_lifecycle_state(verified)
        self.retire_signed_stop(str(authority.deployment_instance_id))
        recovered_applied = (
            state.desired_status == "applied"
            and state.applied_generation == verified.command.generation
            and state.applied_command_fingerprint == verified.command_fingerprint
        )
        if state.desired_status == "quarantined":
            raise EngineLifecycleQuarantined(
                state.quarantine_reason or "deployment lifecycle is durably quarantined"
            )
        was_ready = self._matches_ready_applied(state, verified)
        if was_ready:
            try:
                # Asks the engine of this process. After a restart of the runner the record
                # still says ready, while nothing runs.
                receipt = await self._await_ready(authority)
            except Exception as error:  # noqa: BLE001 - a lost prior engine enters bounded restart
                log.info(
                    "applied_engine_not_running",
                    deployment_instance_id=str(authority.deployment_instance_id),
                    generation=authority.generation,
                    error_type=type(error).__name__,
                )
            else:
                # A running instance's redelivery starts nothing and reads nothing,
                # so a transient read can never refuse it. Neither can an admission that
                # has meanwhile expired: nothing here stops a deployment that runs.
                self._require_ready_identity(receipt, authority)
                return receipt
        # A record left at degraded says that the runner ended before the engine it was
        # starting again was up. Uncounted, a start that ends the process each time, and a
        # container that starts the process each time, would go on without an end.
        instance = str(authority.deployment_instance_id)
        ended_while_restarting = (
            recovered_applied
            and state.observed_status == "degraded"
            and instance not in self._counted_here
        )
        # From here on something is stopped, counted, read with the key or started.
        await self._require_live_admission(verified, entry)
        await self._refuse_replacing_a_released_generation(verified, runtime_spec)
        if was_ready or ended_while_restarting:
            await self._engine.stop(instance)
            restart_count = await self._record_restart(
                delivery_id=delivery_id,
                verified=verified,
                reason_code="engine_missing_after_restart",
                runner_restarted=instance not in self._started_here,
            )
            recovered_applied = True
            # The prior engine is already gone; the reading follows the budget check
            # below and precedes the restart.
            read_before_start = True
        else:
            # Read before the lease and before a running earlier generation is
            # stopped: a reading that fails leaves that generation running. No store
            # write is open while the venue answers.
            await self._require_venue_credential_restrictions(authority, runtime_spec, credential)
            read_before_start = False
            restart_count = state.restart_count
            if (
                state.applied_generation is not None
                and state.applied_generation < verified.command.generation
            ):
                await self._store.record_in_progress_lease(
                    delivery_id=delivery_id,
                    verified=verified,
                    lease_until_ns=self._lease_deadline_ns(),
                )
                instance_id = str(authority.deployment_instance_id)
                await self._stop_within_bound(instance_id)
                self._replaced_earlier[instance_id] = (
                    verified.command.generation,
                    verified.command_fingerprint,
                )
        if restart_count > self._config.restart_budget:
            await self._quarantine(
                delivery_id=delivery_id,
                verified=verified,
                reason_code="restart_budget_exhausted:process_recovery",
                artifact_activation_id=artifact_activation_id,
                artifact_policy_id=artifact_policy_id,
            )
        if read_before_start:
            await self._require_venue_credential_restrictions(authority, runtime_spec, credential)
        return await self._start_with_budget(
            delivery_id=delivery_id,
            verified=verified,
            authority=authority,
            runtime_spec=runtime_spec,
            credential=credential,
            artifact=artifact,
            artifact_activation_id=artifact_activation_id,
            artifact_policy_id=artifact_policy_id,
            restart_count=restart_count,
            recovered_applied=recovered_applied,
        )

    async def apply_non_running(
        self,
        *,
        delivery_id: str,
        verified: Any,
    ) -> None:
        """Apply a signed fail-safe lifecycle state without touching artifact bytes."""

        lifecycle_state = str(verified.command.lifecycle_state)
        if lifecycle_state not in {"paused", "stopped", "archived"}:
            raise EngineLifecycleBlocked(
                "non-running lifecycle application requires paused, stopped or archived"
            )
        authority = EngineLifecycleAuthority.from_verified_command(verified)
        if not self._engine.supports_trading_mode(authority.trading_mode):
            raise EngineLifecycleBlocked("engine does not support the signed trading mode")
        if lifecycle_state == "stopped":
            await self._apply_stop(delivery_id=delivery_id, verified=verified, authority=authority)
            return
        await self._store.load_engine_lifecycle_state(verified)
        self.retire_signed_stop(str(authority.deployment_instance_id))
        await self._store.record_in_progress_lease(
            delivery_id=delivery_id,
            verified=verified,
            lease_until_ns=self._lease_deadline_ns(),
        )
        await self._stop_within_bound(str(authority.deployment_instance_id))
        self._require_no_unfinished_flatten(str(authority.deployment_instance_id))
        await self._store.commit_applied_and_enqueue_lifecycle(
            delivery_id=delivery_id,
            verified=verified,
            engine_handle=None,
            observed_status=lifecycle_state,
            artifact_activation_id=None,
            artifact_policy_id=None,
        )

    async def _apply_stop(
        self,
        *,
        delivery_id: str,
        verified: Any,
        authority: EngineLifecycleAuthority,
    ) -> None:
        """Apply a signed stop only once its node is known not to be running.

        Before the engine is stopped nothing durable is touched beyond the
        lifecycle read and the in-progress lease that every lifecycle operation
        already takes; the boundary capture, its persistence and the terminal fact
        all come after the local stop. A stop whose node outlives its cancellation
        commits nothing and returns, so the delivery is acknowledged rather than
        retried into exhaustion; its outcome is committed when the node is reaped,
        or after a restart by :meth:`recover_pending_stops`.
        """
        instance_id = str(authority.deployment_instance_id)
        key = (instance_id, verified.command.generation, verified.command_fingerprint)
        state = await self._store.load_engine_lifecycle_state(verified)
        if state.stop_reap_pending:
            log.info(
                "engine_stop_reap_pending_redelivery",
                deployment_instance_id=instance_id,
                generation=verified.command.generation,
            )
            return
        await self._store.record_in_progress_lease(
            delivery_id=delivery_id,
            verified=verified,
            lease_until_ns=self._lease_deadline_ns(),
        )
        remembered = self._uncommitted_stops.get(key)
        if remembered is not None:
            boundary, causes = remembered
        else:
            boundary = await self._bounded_stop_boundary(instance_id, verified)
            self._require_no_unfinished_flatten(instance_id)
            causes = boundary.stop_causes()
            if not boundary.node_was_running and (
                state.in_progress_before
                or (state.last_applied_is_running and instance_id not in self._started_here)
            ):
                # Either an earlier attempt of this command took its lease and never
                # committed, or the instance was last applied running and this
                # process never started its node. With nothing running now, the node
                # ended with an earlier process, at a moment nobody observed.
                causes = frozenset({"process_exit_before_confirmation"})
        if not boundary.reaped:
            await self._store.record_stop_pending_reap(
                delivery_id=delivery_id,
                verified=verified,
                stop_requested_at=boundary.stop_requested_at,
            )
            log.error(
                "engine_stop_awaiting_reap",
                deployment_instance_id=instance_id,
                generation=verified.command.generation,
            )
            self._commit_when_reaped(delivery_id, verified, boundary)
            return
        try:
            await self._store.commit_stop_applied_and_enqueue_terminal(
                delivery_id=delivery_id,
                verified=verified,
                boundary=boundary,
                causes=causes,
            )
        except Exception:
            # The node is stopped and its capture is lost with this attempt; the
            # redelivery commits the stop without the valuation, never stops again.
            self._uncommitted_stops[key] = (
                replace(boundary, valuation=None, valuation_failure=None),
                causes | {"capture_persist_failed"},
            )
            raise
        self._uncommitted_stops.pop(key, None)

    async def _stop_at_boundary(self, instance_id: str, verified=None) -> EngineStopBoundary:
        stop_signed = getattr(self._engine, "stop_at_signed_boundary", None)
        if verified is not None and callable(stop_signed):
            return await stop_signed(verified)
        stop_at_boundary = getattr(self._engine, "stop_at_boundary", None)
        if callable(stop_at_boundary):
            return await stop_at_boundary(instance_id)
        # An engine that cannot report its stop boundary offers no valuation of it.
        requested_at = datetime.now(UTC)
        await self._engine.stop(instance_id)
        return EngineStopBoundary(
            stop_requested_at=requested_at,
            node_was_running=True,
            stopped_gracefully=True,
            run_task_failed=False,
            reaped=True,
            stop_effective_at=datetime.now(UTC),
            valuation=None,
            valuation_failure="valuation_unavailable",
        )

    def _commit_when_reaped(
        self, delivery_id: str, verified: Any, boundary: EngineStopBoundary
    ) -> None:
        reap = boundary.reap
        if reap is None:
            raise EngineLifecycleError("an unreaped stop has no reap to wait for")

        async def commit_after_reap() -> None:
            try:
                reaped_at = await reap
                await self._store.commit_stop_applied_and_enqueue_terminal(
                    delivery_id=delivery_id,
                    verified=verified,
                    boundary=replace(
                        boundary,
                        stopped_gracefully=False,
                        reaped=True,
                        reap=None,
                        stop_effective_at=reaped_at,
                        valuation=None,
                        valuation_failure=None,
                    ),
                    causes=frozenset({"stop_timeout"}),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the durable record recovers it on restart
                log.error(
                    "engine_stop_reap_commit_failed",
                    deployment_instance_id=str(verified.command.deployment_instance_id),
                    generation=verified.command.generation,
                    error_type=type(exc).__name__,
                )

        task = asyncio.create_task(
            commit_after_reap(),
            name=f"engine-stop-reap:{verified.command.deployment_instance_id}",
        )
        self._reaps.add(task)
        task.add_done_callback(self._reaps.discard)

    async def reaps_settled(self) -> None:
        """Wait for every stop that is committing after its node was reaped."""
        await asyncio.gather(*tuple(self._reaps), return_exceptions=True)

    async def recover_pending_stops(self) -> None:
        """Commit every stop whose node was still being reaped when the process ended.

        One node lives and dies with its runner process, so after a restart the
        node is known not to be running; when it stopped is not known. Nothing is
        stopped again and no shutdown policy runs.
        """
        for pending in await self._store.list_pending_stop_reaps():
            try:
                await self._store.commit_stop_applied_and_enqueue_terminal(
                    delivery_id=pending.delivery_id,
                    verified=pending.verified,
                    boundary=EngineStopBoundary(
                        stop_requested_at=pending.stop_requested_at,
                        node_was_running=False,
                        stopped_gracefully=False,
                        run_task_failed=False,
                        reaped=True,
                        stop_effective_at=None,
                    ),
                    causes=frozenset({"process_exit_before_confirmation"}),
                )
            except Exception as exc:  # noqa: BLE001 - one stop must not block the others
                log.error(
                    "engine_pending_stop_recovery_failed",
                    deployment_instance_id=str(pending.verified.command.deployment_instance_id),
                    generation=pending.verified.command.generation,
                    error_type=type(exc).__name__,
                )

    async def supervise_once(
        self,
        *,
        delivery_id: str,
        verified: Any,
        runtime_spec: dict[str, Any],
        credential: dict[str, Any],
        artifact: ActivatedEngineArtifactV1,
        artifact_policy_id: str | None = None,
    ) -> EngineReadyReceipt | None:
        authority = self._require_authorized_runtime(verified, runtime_spec, credential)
        artifact_activation_id = artifact.activation_id
        event = await self._engine.wait_terminal(authority)
        self._require_terminal_identity(event, authority)
        state = await self._store.load_engine_lifecycle_state(verified)
        if not self._matches_ready_applied(state, verified):
            return None
        await self._engine.stop(str(authority.deployment_instance_id))
        try:
            return await self._restart_after_terminal(
                delivery_id=delivery_id,
                verified=verified,
                authority=authority,
                event=event,
                runtime_spec=runtime_spec,
                credential=credential,
                artifact=artifact,
                artifact_activation_id=artifact_activation_id,
                artifact_policy_id=artifact_policy_id,
            )
        except EngineStopIncomplete as incomplete:
            # The restart could not stop what it deployed, or would quarantine an
            # instance that still holds the node. Nothing is signed and the node is
            # left as it is, unsupervised: reported, and not raised, since an error
            # here would end the runner's supervision of every instance.
            log.error(
                "engine_supervision_ended_with_node_running",
                deployment_instance_id=str(authority.deployment_instance_id),
                generation=authority.generation,
                reason_code=incomplete.reason_code,
            )
            return None
        except RunnerStateSupersededError:
            # A newer command was recorded while the restart was under way: it owns
            # the instance now. Every write of the restart checks for that, and a
            # start it interrupts stops what it deployed (_start_with_budget), so
            # the supervision ends here, as it does when the engine ends for good.
            log.info(
                "engine_supervision_superseded",
                deployment_instance_id=str(authority.deployment_instance_id),
                generation=authority.generation,
            )
            return None

    async def _restart_after_terminal(
        self,
        *,
        delivery_id: str,
        verified: Any,
        authority: EngineLifecycleAuthority,
        event: EngineTerminalEvent,
        runtime_spec: dict[str, Any],
        credential: dict[str, Any],
        artifact: ActivatedEngineArtifactV1,
        artifact_activation_id: str,
        artifact_policy_id: str | None,
    ) -> EngineReadyReceipt:
        if not event.retryable:
            await self._quarantine(
                delivery_id=delivery_id,
                verified=verified,
                reason_code=event.reason_code,
                artifact_activation_id=artifact_activation_id,
                artifact_policy_id=artifact_policy_id,
            )
        await self._store.record_in_progress_lease(
            delivery_id=delivery_id,
            verified=verified,
            lease_until_ns=self._lease_deadline_ns(),
        )
        restart_count = await self._record_restart(
            delivery_id=delivery_id,
            verified=verified,
            reason_code=event.reason_code,
        )
        if restart_count > self._config.restart_budget:
            await self._quarantine(
                delivery_id=delivery_id,
                verified=verified,
                reason_code=f"restart_budget_exhausted:{event.reason_code}",
                artifact_activation_id=artifact_activation_id,
                artifact_policy_id=artifact_policy_id,
            )
        await self._sleep(self._backoff(restart_count))
        if authority.trading_mode == "live":
            # Renewed first: a newer command that owns the instance ends the restart here,
            # and the lease has to outlast the check.
            await self._store.record_in_progress_lease(
                delivery_id=delivery_id,
                verified=verified,
                lease_until_ns=self._lease_deadline_ns(),
            )
            withdrawn = await self._live_admission.withdrawn(verified=verified)
            if withdrawn is not None:
                await self._give_up_restart(
                    delivery_id=delivery_id,
                    verified=verified,
                    reason_code=LiveAdmissionRefused(withdrawn).reason_code,
                    artifact_activation_id=artifact_activation_id,
                    artifact_policy_id=artifact_policy_id,
                )
        restart_count = await self._read_before_supervised_restart(
            delivery_id=delivery_id,
            verified=verified,
            authority=authority,
            runtime_spec=runtime_spec,
            credential=credential,
            artifact_activation_id=artifact_activation_id,
            artifact_policy_id=artifact_policy_id,
            restart_count=restart_count,
        )
        try:
            return await self._start_with_budget(
                delivery_id=delivery_id,
                verified=verified,
                authority=authority,
                runtime_spec=runtime_spec,
                credential=credential,
                artifact=artifact,
                artifact_activation_id=artifact_activation_id,
                artifact_policy_id=artifact_policy_id,
                restart_count=restart_count,
                recovered_applied=True,
            )
        except LiveTakeoverRefused as refusal:
            await self._give_up_restart(
                delivery_id=delivery_id,
                verified=verified,
                reason_code=refusal.reason_code,
                artifact_activation_id=artifact_activation_id,
                artifact_policy_id=artifact_policy_id,
            )
            raise

    async def _start_with_budget(
        self,
        *,
        delivery_id: str,
        verified: Any,
        authority: EngineLifecycleAuthority,
        runtime_spec: dict[str, Any],
        credential: dict[str, Any],
        artifact: ActivatedEngineArtifactV1,
        artifact_activation_id: str,
        artifact_policy_id: str | None,
        restart_count: int,
        recovered_applied: bool = False,
    ) -> EngineReadyReceipt:
        # Once a start is recorded its instance has reported an equity, and a recovery may
        # find a position whose fills cannot wait for another one.
        first_equity = (
            not recovered_applied
            and isinstance(self._engine, EngineStartEquity)
            and self._engine.requires_start_equity(runtime_spec)
        )
        if first_equity:
            self._store.hold_start_facts(verified)
        while True:
            await self._store.record_in_progress_lease(
                delivery_id=delivery_id,
                verified=verified,
                lease_until_ns=self._lease_deadline_ns(),
            )
            # A crashed engine reuses its artifact. The broker may have lost a
            # newer command while this runner was away. Ask again on each retry,
            # then renew the lease in case a local stop arrived during the read.
            if (
                authority.trading_mode == "live"
                and (recovered_applied or restart_count > 0)
                and self._restart_refusal is not None
            ):
                refusal = await self._restart_refusal(verified)
                await self._store.record_in_progress_lease(
                    delivery_id=delivery_id,
                    verified=verified,
                    lease_until_ns=self._lease_deadline_ns(),
                )
                if refusal is not None:
                    await self._give_up_restart(
                        delivery_id=delivery_id,
                        verified=verified,
                        reason_code=refusal,
                        artifact_activation_id=artifact_activation_id,
                        artifact_policy_id=artifact_policy_id,
                    )
            # Before every attempt: a stop can fill while a start fails.
            takeover = await self._settle_position(
                delivery_id=delivery_id,
                verified=verified,
                runtime_spec=runtime_spec,
                credential=credential,
            )
            handle: str | None = None
            self._started_here.add(str(authority.deployment_instance_id))
            try:
                if takeover is not None:
                    await takeover.begin(verified=verified, restart_count=restart_count)
                handle = await self._engine.deploy(runtime_spec, credential, artifact)
                receipt = await self._await_ready(authority)
                self._require_ready_identity(receipt, authority)
                if takeover is not None:
                    # After the wait for the engine, whose bound it does not share: a slow
                    # reading is not an engine that failed to start.
                    await self._store.record_in_progress_lease(
                        delivery_id=delivery_id,
                        verified=verified,
                        lease_until_ns=self._lease_deadline_ns(),
                    )
                    await takeover.confirm(
                        verified=verified, runtime_spec=runtime_spec, credential=credential
                    )
                start_equity = (
                    {"start_equity": await self._engine.observe_start_equity(authority)}
                    if first_equity
                    else {}
                )
                # Recording the engine is the last thing that can fail while it is
                # already running, so it belongs in the same cleanup scope. Outside it,
                # a failed commit left an engine nobody had a handle for: the retry's
                # deploy was refused as "already deployed", the stop below never ran
                # because that refusal returned no handle, and the record reached
                # quarantined while the engine kept trading.
                await self._commit_engine_ready(
                    delivery_id=delivery_id,
                    verified=verified,
                    handle=handle,
                    recovered_applied=recovered_applied,
                    artifact_activation_id=artifact_activation_id,
                    artifact_policy_id=artifact_policy_id,
                    **start_equity,
                )
                if takeover is not None:
                    await takeover.finish(verified=verified)
            except LiveTakeoverRefused:
                # What it holds is not what the runner recorded. It goes on nowhere, and
                # nothing is closed for it: the stop leaves the position and its stops.
                await self._stop_start_leftover(authority)
                raise
            except EngineDependencyUnavailable as exc:
                raise EngineLifecycleBlocked(str(exc)) from exc
            except EngineDeploymentRefused as exc:
                log.warning(
                    "engine_deployment_refused",
                    deployment_instance_id=str(authority.deployment_instance_id),
                    reason_code=exc.reason_code,
                    detail=str(exc),
                )
                await self._stop_start_leftover(authority)
                await self._quarantine(
                    delivery_id=delivery_id,
                    verified=verified,
                    reason_code=exc.reason_code,
                    artifact_activation_id=artifact_activation_id,
                    artifact_policy_id=artifact_policy_id,
                )
            except asyncio.CancelledError:
                # A newer command or a shutdown cancelled this start. Whatever it
                # deployed must not keep running without an owner; stopping by
                # instance also covers a deploy cancelled before it returned a
                # handle. A cancellation is not a failed attempt, so nothing is
                # recorded and the restart budget is untouched.
                try:
                    await self._stop_start_leftover(authority)
                except Exception as stop_error:  # noqa: BLE001 - the cancellation goes on
                    log.error(
                        "engine_start_cancel_stop_incomplete",
                        deployment_instance_id=str(authority.deployment_instance_id),
                        generation=authority.generation,
                        error_type=type(stop_error).__name__,
                        reason_code=(
                            stop_error.reason_code
                            if isinstance(stop_error, EngineStopIncomplete)
                            else None
                        ),
                    )
                raise
            except Exception as exc:  # noqa: BLE001 - typed terminal mapping below
                try:
                    # Every secret the credential carries, the OKX passphrase included.
                    # The redactor ignores values shorter than 8 characters, so a
                    # passphrase that short is still not replaced here.
                    error = RuntimeLogRedactor(
                        (
                            credential.get("api_key", ""),
                            credential.get("api_secret", ""),
                            credential.get("api_passphrase", ""),
                        )
                    ).message(str(exc) or type(exc).__name__)
                except RuntimeLogFactError:
                    error = "<redacted: invalid runtime error message>"
                log.warning(
                    "engine_start_attempt_failed",
                    deployment_instance_id=str(authority.deployment_instance_id),
                    error_type=type(exc).__name__,
                    error=error,
                    restart_count=restart_count,
                )
                # By instance, whatever this attempt got back: a deploy can fail after
                # its node was registered, and a host that still holds a node refuses
                # the next deploy without a handle. A stop that does not finish ends
                # the start here, unrecorded: nothing is deployed again and nothing
                # is quarantined while the node may run.
                await self._stop_start_leftover(authority)
                reason_code = (
                    "engine_ready_timeout"
                    if isinstance(exc, TimeoutError)
                    else "engine_start_failed"
                )
                if restart_count >= self._config.restart_budget:
                    await self._quarantine(
                        delivery_id=delivery_id,
                        verified=verified,
                        reason_code=reason_code,
                        artifact_activation_id=artifact_activation_id,
                        artifact_policy_id=artifact_policy_id,
                    )
                restart_count = await self._record_restart(
                    delivery_id=delivery_id,
                    verified=verified,
                    reason_code=reason_code,
                )
                await self._sleep(self._backoff(restart_count))
                continue
            return receipt

    async def _commit_engine_ready(
        self,
        *,
        delivery_id: str,
        verified: Any,
        handle: str,
        recovered_applied: bool,
        artifact_activation_id: str,
        artifact_policy_id: str | None,
        **start_equity: Any,
    ) -> None:
        """Record a started engine. Both exits are the same step, so both are guarded."""
        if recovered_applied:
            await self._store.commit_recovered_engine_ready(
                verified=verified,
                engine_handle=handle,
                observed_status="ready",
                artifact_activation_id=artifact_activation_id,
                artifact_policy_id=artifact_policy_id,
            )
            return
        await self._store.commit_applied_and_enqueue_lifecycle(
            delivery_id=delivery_id,
            verified=verified,
            engine_handle=handle,
            observed_status="ready",
            artifact_activation_id=artifact_activation_id,
            artifact_policy_id=artifact_policy_id,
            **start_equity,
        )

    async def _quarantine(
        self,
        *,
        delivery_id: str,
        verified: Any,
        reason_code: str,
        artifact_activation_id: str | None,
        artifact_policy_id: str | None,
    ) -> None:
        # The quarantine says the instance is stopped. Every path here has stopped
        # the engine or never started it; an engine that reports its node is still
        # asked, and a node it still reports is not signed over.
        instance_id = str(verified.command.deployment_instance_id)
        if isinstance(self._engine, EngineNodeCapacity):
            holder = self._engine.node_holder()
            if holder is not None and holder.deployment_instance_id == instance_id:
                raise EngineStopIncomplete("node_still_held")
        await self._store.commit_verified_command_outcome_and_enqueue_fact(
            delivery_id=delivery_id,
            verified=verified,
            outcome="retry_exhausted",
            reason_code=reason_code,
            engine_handle=None,
            observed_status="quarantined",
            lifecycle_state="stopped",
            artifact_activation_id=artifact_activation_id,
            artifact_policy_id=artifact_policy_id,
        )
        raise EngineLifecycleQuarantined(reason_code)

    async def _give_up_restart(self, *, verified: Any, reason_code: str, **outcome: Any) -> None:
        """Quarantine a crashed engine that is not started again, and say what that leaves."""

        try:
            await self._quarantine(verified=verified, reason_code=reason_code, **outcome)
        except EngineLifecycleQuarantined:
            report_left_unwatched(log, verified, reason_code)
            raise

    async def refuse_before_activation(
        self,
        *,
        delivery_id: str,
        verified: Any,
        reason_code: str,
    ) -> None:
        """Quarantine a command refused before its artifact is activated; always raises.

        The same outcome as a deployment the engine refuses: committed as
        ``retry_exhausted`` with the refusal's reason and raised as quarantined,
        so it is never retried and records no restart. It comes before the
        readiness probe of a recovery as well, so a recovered instance refused
        here keeps the restart count it had. A node this process started for the
        instance is stopped first; a node of an earlier process ended with it.
        No activation is named: this command activated nothing, and the store
        accepts an activation only once it is durably active.
        """

        state = await self._store.load_engine_lifecycle_state(verified)
        if state.desired_status == "quarantined":
            raise EngineLifecycleQuarantined(state.quarantine_reason or reason_code)
        instance = str(verified.command.deployment_instance_id)
        log.warning(
            "engine_deployment_refused",
            deployment_instance_id=instance,
            reason_code=reason_code,
            stage="before_activation",
        )
        if instance in self._started_here:
            await self._engine.stop(instance)
        await self._quarantine(
            delivery_id=delivery_id,
            verified=verified,
            reason_code=reason_code,
            artifact_activation_id=None,
            artifact_policy_id=None,
        )

    async def commit_refusal(
        self,
        *,
        delivery_id: str,
        verified: Any,
        reason_code: str,
    ) -> None:
        """Commit and sign a final refusal for a command the engine never started.

        Used by startup recovery, which has no delivery to terminate. Unlike a
        command's own refusal it may follow an earlier applied outcome of the same
        command, recorded before the runner restarted: that engine ended with the
        previous process, and this outcome says it was not started again.
        """

        await self._store.commit_verified_command_outcome_and_enqueue_fact(
            delivery_id=delivery_id,
            verified=verified,
            outcome="retry_exhausted",
            reason_code=reason_code,
            engine_handle=None,
            observed_status="quarantined",
            lifecycle_state="stopped",
            artifact_activation_id=None,
            artifact_policy_id=None,
        )

    async def _record_restart(
        self,
        *,
        delivery_id: str,
        verified: Any,
        reason_code: str,
        runner_restarted: bool = False,
    ) -> int:
        count = await self._store.record_engine_restart(
            delivery_id=delivery_id,
            verified=verified,
            reason_code=reason_code,
            lease_until_ns=self._lease_deadline_ns(),
            runner_restarted=runner_restarted,
        )
        self._counted_here.add(str(verified.command.deployment_instance_id))
        return count

    async def _await_ready(self, authority: EngineLifecycleAuthority) -> EngineReadyReceipt:
        return await asyncio.wait_for(
            self._engine.wait_ready(
                authority,
                timeout_secs=self._config.readiness_timeout_secs,
            ),
            timeout=self._config.readiness_timeout_secs,
        )

    def _require_authorized_runtime(
        self,
        verified: Any,
        runtime_spec: dict[str, Any],
        credential: dict[str, Any],
    ) -> EngineLifecycleAuthority:
        if not self._artifact_capability.ready:
            raise EngineLifecycleBlocked("artifact runtime capability is not READY")
        authority = EngineLifecycleAuthority.from_verified_command(verified)
        mode = str(runtime_spec.get("trading_mode") or "")
        if mode != authority.trading_mode:
            raise EngineLifecycleBlocked("runtime spec mode differs from signed command")
        if not self._engine.supports_trading_mode(mode):
            raise EngineLifecycleBlocked(f"execution engine does not support signed mode {mode}")
        connector = str(runtime_spec.get("connector") or "")
        if not connector or not self._engine.supports_venue(connector, mode):
            raise EngineLifecycleBlocked("execution engine does not support the signed venue")
        if mode in {"testnet", "live"} and credential.get("permission_scope") != (
            "trade_no_withdraw"
        ):
            raise EngineLifecycleBlocked(
                "real-venue credential must be scoped to trade_no_withdraw"
            )
        if mode == "live":
            if not runtime_spec.get("promotion_id") or not runtime_spec.get(
                "promotion_evidence_digest"
            ):
                raise EngineLifecycleBlocked(
                    "live execution lacks signed control-plane promotion evidence"
                )
        return authority

    async def _refuse_replacing_a_released_generation(
        self, verified: Any, runtime_spec: Mapping[str, Any]
    ) -> None:
        """Refuse for good a newer generation of a deployment whose opening was released.

        Nothing here can show that a new generation goes on with the orders and the position
        of the released one, so it would trade beside them. A new deployment instance opens
        its account anew; the same generation may still be started again.
        """

        if not takes_a_position_over(runtime_spec, str(verified.command.trading_mode)):
            return
        released = await self._store.load_released_generation(
            verified.command.deployment_instance_id
        )
        if released is not None and verified.command.generation > released:
            raise LiveTakeoverRefused("new_generation_unsupported")

    @property
    def position_takeover(self) -> PositionTakeover | None:
        return self._position_takeover

    async def _settle_position(
        self,
        *,
        delivery_id: str,
        verified: Any,
        runtime_spec: Mapping[str, Any],
        credential: Mapping[str, Any],
    ) -> PositionTakeover | None:
        """Settle a released deployment's books with its account; raise only a final refusal.

        Returns what takes the position over, or None where there is none to take over.

        A reading that could not be taken is repeated here, with the attempts and back-off of
        a command delivery and the lease refreshed each time. It is no engine failure and
        spends no restart; once the attempts are gone the refusal is final, because nobody
        can say what the engine would start on.
        """

        command = verified.command
        if not takes_a_position_over(runtime_spec, str(command.trading_mode)):
            return None
        if await self._store.load_released_generation(command.deployment_instance_id) is None:
            return None  # It never traded: the opening release judges the account it starts on.
        if self._position_takeover is None:
            raise LiveTakeoverRefused("unsupported_takeover_scope")
        policy = self._config.credential_read_policy
        attempt = 0
        while True:
            attempt += 1
            await self._store.record_in_progress_lease(
                delivery_id=delivery_id, verified=verified, lease_until_ns=self._lease_deadline_ns()
            )
            try:
                await self._position_takeover.settle(
                    verified=verified, runtime_spec=runtime_spec, credential=credential
                )
                return self._position_takeover
            except LiveTakeoverUnavailable as unavailable:
                fields = {
                    "deployment_instance_id": str(command.deployment_instance_id),
                    "generation": command.generation,
                    "reason_code": unavailable.code.value,
                    "attempt": attempt,
                    "max_attempts": policy.max_deliver,
                }
                asked = unavailable.retry_after_secs or 0.0
                # A venue that bans the address can ask for days. Nobody watches the position
                # meanwhile, so past the policy's longest wait a person is told instead.
                if attempt >= policy.max_deliver or asked > max(policy.backoff_seconds):
                    log.error("live_takeover_reading_given_up", **fields, asked_to_wait_secs=asked)
                    raise LiveTakeoverRefused("venue_snapshot_unavailable") from unavailable
                delay = max(policy.backoff_for(attempt), asked)
                log.warning("live_takeover_reading_retry_scheduled", **fields, retry_in_secs=delay)
            await self._sleep(delay)

    async def _require_live_admission(self, verified: Any, entry: Entry) -> None:
        """Refuse a live start for good unless the runtime is admitted at this moment."""

        if str(verified.command.trading_mode) != "live":
            return
        code = await self._live_admission.refusal(entry=entry, verified=verified)
        if code is not None:
            raise LiveAdmissionRefused(code)

    async def _require_venue_credential_restrictions(
        self,
        authority: EngineLifecycleAuthority,
        runtime_spec: dict[str, Any],
        credential: dict[str, Any],
    ) -> None:
        """Admit a real-venue start only on the venue's own reading of its credential.

        The declared ``permission_scope`` check in :meth:`_require_authorized_runtime`
        stays as a second layer. A live start needs a reading that passed, or a venue
        with no reading implemented; a testnet start proceeds and is logged as not
        read. A refusal the reading settles, a live start with no reading taken and a
        supervisor composed without a check raise :class:`EngineLifecycleRefused`,
        which is final; a reading that could not be taken raises a retryable
        :class:`EngineLifecycleBlocked`.
        """

        mode = authority.trading_mode
        if mode not in {"testnet", "live"}:
            return
        connector = str(runtime_spec.get("connector") or "")
        context = {
            "deployment_instance_id": str(authority.deployment_instance_id),
            "generation": authority.generation,
            "connector": connector,
            "trading_mode": mode,
        }
        check = self._venue_credential_restrictions
        if check is None:
            outcome = VenueCredentialRestrictions(
                status="not_read", reason_code="venue_credential_check_not_composed"
            )
        else:
            try:
                outcome = await check(connector, mode, credential)
            except VenueCredentialRestrictionsError as error:
                reason_code = _closed_reason(error.reason_code)
                log.warning(
                    "venue_credential_restrictions_refused",
                    reason_code=reason_code,
                    final=error.violation,
                    **context,
                )
                if error.violation:
                    raise EngineLifecycleCredentialRejected(reason_code) from None
                raise EngineLifecycleCredentialUnavailable(reason_code) from None
            except Exception as error:
                # A defect in the check is not a verdict on the credential: the start
                # stays blocked and is retried. Only the type is logged, since the
                # message of an arbitrary error may carry what it was handed.
                log.error(
                    "venue_credential_check_failed",
                    error_type=type(error).__name__,
                    **context,
                )
                raise EngineLifecycleCredentialUnavailable(
                    "venue_credential_check_failed"
                ) from None
        status = getattr(outcome, "status", None)
        if status not in {"verified", "not_read", "not_applicable"}:
            # A check that answers outside its own contract is a defect in the
            # check, as when it raises, not a verdict on the credential.
            log.error("venue_credential_restrictions_status_invalid", **context)
            raise EngineLifecycleCredentialUnavailable(
                "venue_credential_restrictions_status_invalid"
            )
        reason_code = _closed_reason(getattr(outcome, "reason_code", None))
        if mode == "live" and status == "not_read":
            log.warning(
                "venue_credential_restrictions_refused",
                reason_code=reason_code,
                final=True,
                **context,
            )
            raise EngineLifecycleCredentialRejected(reason_code)
        log.info(f"venue_credential_restrictions_{status}", reason_code=reason_code, **context)
        await self._require_venue_account_identity(runtime_spec, credential, context)

    async def _require_venue_account_identity(
        self,
        runtime_spec: dict[str, Any],
        credential: dict[str, Any],
        context: dict[str, Any],
    ) -> None:
        """Start only on the account the specification names, in testnet as in live.

        A sealed credential can be replaced by another account's under the same
        reference. Everything a started engine reports is recorded against the named
        account, so an account that could not be read refuses the start as well: the
        first failed reading is already an error, because after the attempts run out
        nothing here watches the positions the account may hold.
        """

        if context["connector"] not in _ACCOUNT_IDENTITY_CONNECTORS:
            return
        if self._venue_account_identity is None:
            reason_code = _closed_reason("venue_account_identity_check_not_composed")
            log.error("venue_account_identity_refused", reason_code=reason_code, **context)
            raise EngineLifecycleCredentialRejected(reason_code)
        try:
            await self._venue_account_identity(runtime_spec, credential)
        except VenueCredentialRestrictionsError as error:
            reason_code = _closed_reason(error.reason_code)
            log.error(
                "venue_account_identity_refused"
                if error.violation
                else "venue_account_identity_unread",
                reason_code=reason_code,
                final=error.violation,
                **context,
            )
            if error.violation:
                raise EngineLifecycleCredentialRejected(reason_code) from None
            raise EngineLifecycleCredentialUnavailable(reason_code) from None
        except Exception as error:
            log.error(
                "venue_account_identity_check_failed",
                error_type=type(error).__name__,
                **context,
            )
            raise EngineLifecycleCredentialUnavailable(
                "venue_account_identity_check_failed"
            ) from None

    async def _read_before_supervised_restart(
        self,
        *,
        delivery_id: str,
        verified: Any,
        authority: EngineLifecycleAuthority,
        runtime_spec: dict[str, Any],
        credential: dict[str, Any],
        artifact_activation_id: str,
        artifact_policy_id: str | None,
        restart_count: int,
    ) -> int:
        """Read the credential again before a crashed engine is restarted.

        The engine is already stopped. A refusal the reading settles quarantines the
        instance, as a final terminal event does. A reading that could not be taken
        is retried with the attempts and back-off of a command delivery, refreshing
        the lease each time, and quarantines the instance once they are spent. It
        does not spend the engine restart budget, which counts engine failures, and
        it never escapes as an error, which would stop the runner's supervision of
        every instance.
        """

        policy = self._config.credential_read_policy
        attempt = 0
        while True:
            attempt += 1
            try:
                await self._require_venue_credential_restrictions(
                    authority, runtime_spec, credential
                )
                return restart_count
            except EngineLifecycleRefused as refusal:
                await self._give_up_restart(
                    delivery_id=delivery_id,
                    verified=verified,
                    reason_code=refusal.reason_code,
                    artifact_activation_id=artifact_activation_id,
                    artifact_policy_id=artifact_policy_id,
                )
            except EngineLifecycleBlocked as unavailable:
                code = getattr(getattr(unavailable, "code", None), "value", "unavailable")
                if attempt >= policy.max_deliver:
                    await self._give_up_restart(
                        delivery_id=delivery_id,
                        verified=verified,
                        reason_code=f"venue_credential_unavailable:{code}",
                        artifact_activation_id=artifact_activation_id,
                        artifact_policy_id=artifact_policy_id,
                    )
                delay = policy.backoff_for(attempt)
                log.warning(
                    "engine_restart_credential_reading_retry_scheduled",
                    deployment_instance_id=str(authority.deployment_instance_id),
                    generation=authority.generation,
                    reason_code=code,
                    attempt=attempt,
                    max_attempts=policy.max_deliver,
                    retry_in_seconds=delay,
                    last_attempt_in_seconds=policy.waits_before_last(attempt),
                    consequence=UNWATCHED_AFTER_LAST_ATTEMPT,
                )
                # Renewed before the wait, and for the wait as well as the reading
                # after it, so the lease never lapses while the restart is pending. A
                # newer command replacing this one raises RunnerStateSupersededError,
                # which ends the supervision in supervise_once.
                await self._store.record_in_progress_lease(
                    delivery_id=delivery_id,
                    verified=verified,
                    lease_until_ns=self._lease_deadline_ns(extra_secs=delay),
                )
                await self._sleep(delay)

    def retire_signed_stop(self, instance_id: str) -> None:
        """Require any earlier signed stop to finish before another action takes over.

        A host can still be preparing stop recovery when it reports no node.
        A refusal must also wait for a reap returned after the last timeout.
        """
        pending = self._signed_stops.get(instance_id)
        if pending is None:
            return
        task = pending[2]
        if not task.done():
            raise EngineStopIncomplete("stop_timeout")
        if not task.cancelled() and task.exception() is None:
            boundary = task.result()
            if not boundary.reaped:
                reap = boundary.reap
                if (
                    not asyncio.isfuture(reap)
                    or not reap.done()
                    or reap.cancelled()
                    or reap.exception() is not None
                ):
                    raise EngineStopIncomplete("node_still_reaping")
        del self._signed_stops[instance_id]

    async def _capture_signed_stop(self, instance_id: str, verified) -> EngineStopBoundary:
        boundary = await self._stop_at_boundary(instance_id, verified)
        if boundary.reap is not None and not asyncio.isfuture(boundary.reap):
            # The engine contract allows any awaitable. A late result must be
            # observable both by a retry and by the exhaustion path.
            boundary = replace(boundary, reap=asyncio.ensure_future(boundary.reap))
        return boundary

    async def _signed_stop_boundary(self, instance_id: str, verified) -> EngineStopBoundary:
        identity = (verified.command.generation, verified.command_fingerprint)
        pending = self._signed_stops.get(instance_id)
        if pending is None or pending[:2] != identity:
            self.retire_signed_stop(instance_id)
            task = asyncio.create_task(self._capture_signed_stop(instance_id, verified))
            # A cancelled delivery can be the last waiter in this process.
            # Observe errors even then. A retry still receives the original result.
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            self._signed_stops[instance_id] = (*identity, task)
        else:
            task = pending[2]
        done, _ = await asyncio.wait({task}, timeout=self._config.refusal_stop_timeout_secs)
        if not done:
            raise EngineStopIncomplete("stop_timeout")
        del self._signed_stops[instance_id]
        return task.result()

    async def _bounded_stop_boundary(self, instance_id: str, verified=None) -> EngineStopBoundary:
        """Bound the caller's wait, keeping the host's single-flight stop intact.

        A timeout gives us no boundary to commit. An actual boundary with a
        pending reap must still reach the signed stop's durable recovery path.
        """
        try:
            if verified is not None and callable(
                getattr(self._engine, "stop_at_signed_boundary", None)
            ):
                return await self._signed_stop_boundary(instance_id, verified)
            return await asyncio.wait_for(
                self._stop_at_boundary(instance_id, verified),
                timeout=self._config.refusal_stop_timeout_secs,
            )
        except TimeoutError as error:
            raise EngineStopIncomplete("stop_timeout") from error
        except EngineFlattenUnfinished as error:
            raise EngineStopIncomplete("flatten_unfinished") from error
        except EngineFlattenNotAdmitted as error:
            raise EngineStopIncomplete("flatten_not_admitted") from error
        except EngineStopUnprotected as error:
            raise EngineStopIncomplete("position_unprotected") from error

    def _require_no_unfinished_flatten(self, instance_id: str) -> None:
        """Before a stop, pause or archive is applied: no run of the instance lost its node
        while its stop was closing the position, or while it waited for the positions it
        keeps to be covered by stops.

        That stop failed, and the one tried after it finds nothing running and succeeds,
        having closed or covered nothing. Applied, it would record the instance as one that
        was stopped as its policy asks. A command that runs the instance is not held back by
        this: its start is what guards the position.
        """
        unfinished = getattr(self._engine, "flatten_unfinished", None)
        if callable(unfinished) and unfinished(instance_id):
            raise EngineStopIncomplete("flatten_unfinished")
        unprotected = getattr(self._engine, "preserve_unprotected", None)
        if callable(unprotected) and unprotected(instance_id):
            raise EngineStopIncomplete("position_unprotected")

    async def _stop_within_bound(self, instance_id: str) -> None:
        """Stop the instance's node for a command, or raise EngineStopIncomplete.

        A plain stop waits for a node that outlives its cancellation without bound,
        and a command waiting on it holds the runner's one unacknowledged control
        message. This stop runs the same shutdown policy, but a node left to the
        engine's background reap, or a stop still running at the bound, is a stop
        that did not finish: the command is retried, and the next attempt joins the
        engine's stop that is still going on.
        """

        boundary = await self._bounded_stop_boundary(instance_id)
        if not boundary.reaped:
            raise EngineStopIncomplete("node_still_reaping")

    async def _stop_start_leftover(self, authority: EngineLifecycleAuthority) -> None:
        """Stop what a failed start may have left running, within the same bound."""

        try:
            await self._stop_within_bound(str(authority.deployment_instance_id))
        except EngineStopIncomplete as error:
            raise EngineStopIncomplete(error.reason_code, cleanup=True) from error
        except Exception as error:  # noqa: BLE001 - failure of this instance's cleanup only
            # A host failure cannot confirm a stop. Keep the supervised restart
            # on the same instance-local path as a timeout, without host text.
            raise EngineStopIncomplete("cleanup_stop_failed", cleanup=True) from error

    def stopped_earlier_generation_for(self, verified: Any) -> bool:
        """Whether an apply of this very command stopped the instance's earlier
        generation in this process.

        Once it has, any node of the instance is the replacement's, whatever the
        engine can say about its generation.
        """

        return self._replaced_earlier.get(str(verified.command.deployment_instance_id)) == (
            verified.command.generation,
            verified.command_fingerprint,
        )

    async def stop_replaced_generation(self, verified: Any) -> bool:
        """Stop the instance's node before a refusal that says it is stopped is signed.

        The engine runs the shutdown policy of the generation that is running, as a
        plain stop does. Unlike a plain stop this does not wait for a node that
        outlives its cancellation to be reaped: it returns False, a stop that has
        not finished, and the engine reaps the node in the background. The stop
        signs and records nothing itself. It is bounded by
        ``refusal_stop_timeout_secs`` and raises TimeoutError past it; an engine
        stop is single-flight per instance, so the next attempt joins a stop that
        is still running.
        """

        instance_id = str(verified.command.deployment_instance_id)
        log.warning(
            "engine_replaced_generation_stopped_for_refusal",
            deployment_instance_id=instance_id,
            refused_generation=verified.command.generation,
        )
        boundary = await asyncio.wait_for(
            self._stop_at_boundary(instance_id),
            timeout=self._config.refusal_stop_timeout_secs,
        )
        return boundary.reaped

    @staticmethod
    def _matches_ready_applied(state: EngineLifecycleDurableState, verified: Any) -> bool:
        return (
            state.desired_status == "applied"
            and state.applied_generation == verified.command.generation
            and state.applied_command_fingerprint == verified.command_fingerprint
            and state.observed_status == "ready"
            and state.engine_handle is not None
        )

    @staticmethod
    def _require_ready_identity(
        receipt: EngineReadyReceipt, authority: EngineLifecycleAuthority
    ) -> None:
        if (
            receipt.deployment_instance_id != authority.deployment_instance_id
            or receipt.deployment_spec_id != authority.deployment_spec_id
            or receipt.deployment_spec_digest != authority.deployment_spec_digest
            or receipt.generation != authority.generation
        ):
            raise EngineLifecycleError("engine ready receipt differs from signed command authority")

    @staticmethod
    def _require_terminal_identity(
        event: EngineTerminalEvent, authority: EngineLifecycleAuthority
    ) -> None:
        if (
            event.deployment_instance_id != authority.deployment_instance_id
            or event.deployment_spec_id != authority.deployment_spec_id
            or event.generation != authority.generation
        ):
            raise EngineLifecycleError(
                "engine terminal event differs from signed command authority"
            )

    def _lease_deadline_ns(self, extra_secs: float = 0.0) -> int:
        seconds = (
            self._config.readiness_timeout_secs + self._config.restart_backoff_max_secs + extra_secs
        )
        return self._clock_ns() + max(1, int(seconds * 1_000_000_000))

    def _backoff(self, restart_count: int) -> float:
        delay = self._config.restart_backoff_initial_secs * (2 ** max(0, restart_count - 1))
        return min(delay, self._config.restart_backoff_max_secs)


__all__ = [
    "EngineLifecycleBlocked",
    "EngineLifecycleConfig",
    "EngineLifecycleCredentialRejected",
    "EngineLifecycleCredentialUnavailable",
    "EngineLifecycleDurableState",
    "EngineLifecycleError",
    "EngineLifecycleQuarantined",
    "EngineLifecycleRefused",
    "EngineLifecycleSupervisor",
    "EngineStopIncomplete",
    "VenueCredentialRestrictions",
    "VenueCredentialRestrictionsCheck",
    "VenueCredentialRestrictionsError",
]
