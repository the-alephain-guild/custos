"""Sole V1 command-to-verified-artifact-to-engine coordination path."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID

from custos.artifacts.development_runtime import (
    ActivatedDevelopmentStrategyArtifact,
    DevelopmentArtifactRuntimeBlocked,
    DevelopmentStrategyArtifactRuntimeV1,
    PreparedDevelopmentStrategyArtifact,
)
from custos.artifacts.development_source import DevelopmentSourceVerificationError
from custos.artifacts.errors import ArtifactVerificationError
from custos.artifacts.release_resolver import (
    StrategyReleaseArtifactResolverV1,
    StrategyReleaseResolutionRejected,
    StrategyReleaseResolutionUnavailable,
)
from custos.artifacts.runtime import (
    ActivatedStrategyArtifact,
    ArtifactRuntimeActivationError,
    ArtifactRuntimeBlocked,
    PreparedStrategyArtifact,
    RuntimeEntryPointLoader,
    StrategyArtifactRuntimeV1,
)
from custos.core.engine_lifecycle import (
    UNWATCHED_AFTER_LAST_ATTEMPT,
    EngineLifecycleBlocked,
    EngineLifecycleQuarantined,
    EngineLifecycleRefused,
    EngineLifecycleSupervisor,
    EngineStopIncomplete,
    report_left_unwatched,
)
from custos.core.engine_protocol import EngineNodeCapacity, EngineNodeHolder, EngineReadyReceipt
from custos.core.live_admission import Entry
from custos.core.log import get_logger
from custos.core.runner_command_intake import (
    CommandDeliveryPolicy,
    CommandIntakeCoordinator,
    CommandIntakeDurability,
    CommandIntakeResult,
    CommandIntakeStatus,
    CommandTerminalOutcome,
    InboundCommandDelivery,
    VerifiedRunnerCommand,
)
from custos.core.runner_fact import (
    RefusalPendingStop,
    RunnerFactContractError,
    RunnerStateSupersededError,
)
from custos.core.runtime_authority import RuntimeStopEvidencePending
from custos.core.toolkit_identity import (
    RuntimeToolkitIdentity,
    build_identity_of_prepared,
    judge,
    observe_runtime_toolkit_identity,
)

logger = logging.getLogger(__name__)
_slog = get_logger("custos.runner_command_runtime")


class RunnerCredentialResolutionError(RuntimeError):
    """Base error for resolving a signed credential-scope reference."""


class RunnerCredentialResolutionUnavailable(RunnerCredentialResolutionError):
    """The local credential capability is temporarily unavailable."""


class RunnerCredentialResolutionRejected(RunnerCredentialResolutionError):
    """The signed scope does not resolve to an authorized local credential."""


class RunnerEngineCapacityError(RuntimeError):
    """The runner's one engine node is held by another deployment instance."""

    reason_code: str

    def __init__(self, holder_instance_id: str) -> None:
        super().__init__(
            f"{self.reason_code}: deployment instance {holder_instance_id!r} holds the "
            "runner's engine node"
        )
        self.holder_instance_id = holder_instance_id


class RunnerEngineOccupied(RunnerEngineCapacityError):
    """Another instance holds the node; this command cannot start here."""

    reason_code = "runner_engine_occupied"


class RunnerEngineReleasing(RunnerEngineCapacityError):
    """The instance holding the node is being stopped; the node will be free."""

    reason_code = "runner_engine_releasing"


class RunnerCredentialResolverV1(Protocol):
    async def resolve(
        self,
        verified: VerifiedRunnerCommand,
        credential_scope: object,
    ) -> dict[str, Any]: ...


class RefusalSettlementDurability(CommandIntakeDurability, Protocol):
    """The store a refusal signed as stopped needs besides command intake."""

    async def check_terminal_outcome_committable(
        self,
        *,
        verified: VerifiedRunnerCommand,
        outcome: Any,
        reject_if_applied: bool = True,
    ) -> None: ...

    async def record_refusal_pending_stop(
        self,
        *,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        outcome: Any,
        reason_code: str,
        stage: Any,
        attempts: int,
        running_generation: int | None = None,
        running_command_fingerprint: str | None = None,
    ) -> None: ...

    async def load_refusal_pending_stop(
        self, deployment_instance_id: Any
    ) -> RefusalPendingStop | None: ...

    async def delete_refusal_pending_stop(self, verified: VerifiedRunnerCommand) -> bool: ...


class RunnerCommandRuntimeStatus(StrEnum):
    INTAKE_HANDLED = "intake_handled"
    APPLIED_ACKED = "applied_acked"
    RETRY_SCHEDULED = "retry_scheduled"
    TERMINAL_REJECTED = "terminal_rejected"
    TERMINAL_QUARANTINED = "terminal_quarantined"
    # Acknowledged and durably recorded, but neither applied nor refused: the
    # runner cannot sign for the instance until it restarts with a capability
    # that binds it, and then recovers and reports it.
    DEFERRED_AWAITING_BINDING = "deferred_awaiting_binding"
    DEFERRED_AWAITING_STOP_EVIDENCE = "deferred_awaiting_stop_evidence"
    # Acknowledged and refused, but not signed: the instance's node could not be
    # stopped. The refusal is kept durably and signed by a background stop once
    # no node runs; a newer command for the instance takes it over.
    DEFERRED_AWAITING_REFUSAL_STOP = "deferred_awaiting_refusal_stop"


@dataclass(frozen=True, slots=True)
class RunnerCommandRuntimeResult:
    status: RunnerCommandRuntimeStatus
    intake: CommandIntakeResult
    activation_id: str | None = None
    ready_receipt: EngineReadyReceipt | None = None
    reason_code: str | None = None


@dataclass(frozen=True, slots=True)
class RunningDeployment:
    verified: VerifiedRunnerCommand
    runtime_spec: Mapping[str, Any]
    credential: Mapping[str, Any] = field(repr=False)


class RunnerCommandRuntimeCoordinator:
    """Coordinate the one first-production command path and its ACK boundary."""

    def __init__(
        self,
        *,
        intake: CommandIntakeCoordinator,
        durability: RefusalSettlementDurability,
        release_resolver: StrategyReleaseArtifactResolverV1,
        artifact_runtime: StrategyArtifactRuntimeV1 | None,
        development_artifact_runtime: DevelopmentStrategyArtifactRuntimeV1 | None = None,
        entry_point_loader: RuntimeEntryPointLoader,
        credential_resolver: RunnerCredentialResolverV1,
        engine_lifecycle: EngineLifecycleSupervisor,
        delivery_policy: CommandDeliveryPolicy,
        capability_binding: Callable[[VerifiedRunnerCommand], str | None],
        node_capacity: EngineNodeCapacity | None = None,
        papertrade_opening_verifier: Callable[[VerifiedRunnerCommand], Awaitable[None]]
        | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        runtime_toolkit_identity: Callable[
            [], RuntimeToolkitIdentity
        ] = observe_runtime_toolkit_identity,
    ) -> None:
        self._intake = intake
        self._durability = durability
        self._release_resolver = release_resolver
        self._artifact_runtime = artifact_runtime
        self._development_artifact_runtime = development_artifact_runtime
        self._entry_point_loader = entry_point_loader
        self._credential_resolver = credential_resolver
        self._engine_lifecycle = engine_lifecycle
        try:
            supervise_once = engine_lifecycle.supervise_once
        except AttributeError as exc:
            raise TypeError("engine lifecycle must provide supervise_once") from exc
        if not callable(supervise_once):
            raise TypeError("engine lifecycle supervise_once must be callable")
        self._policy = delivery_policy
        # Why the capability cannot yet sign for a command's instance, or None.
        self._capability_binding = capability_binding
        # The engine's one-node limit, or None for an engine without one.
        self._node_capacity = node_capacity
        self._papertrade_opening_verifier = papertrade_opening_verifier
        self._runtime_toolkit_identity = runtime_toolkit_identity
        self._engine_supervisions: dict[object, asyncio.Task[None]] = {}
        self._engine_supervision_contexts: dict[object, dict[str, Any]] = {}
        # Background stops of refusals kept until their instance's node is stopped.
        self._pending_stops: dict[object, asyncio.Task[None]] = {}
        self._sleep = sleep
        self._engine_supervision_failures: asyncio.Queue[BaseException] = asyncio.Queue()
        # One lifecycle operation per deployment at a time, and the background
        # recovery a restarted runner started for it, if one is still running.
        self._lifecycle_locks: dict[object, asyncio.Lock] = {}
        self._recoveries: dict[object, asyncio.Task[None]] = {}

    async def process(self, delivery: InboundCommandDelivery) -> RunnerCommandRuntimeResult:
        intake = await self._intake.process(delivery)
        if intake.status not in {
            CommandIntakeStatus.PREPARED_FOR_APPLY,
            CommandIntakeStatus.IDEMPOTENT_PENDING,
            CommandIntakeStatus.PENDING_STOPPED_OUTCOME,
        }:
            return RunnerCommandRuntimeResult(
                status=RunnerCommandRuntimeStatus.INTAKE_HANDLED,
                intake=intake,
                reason_code=intake.reason_code,
            )
        verified = intake.verified
        if verified is None:
            raise RuntimeError("applicable command intake result lost verified authority")
        instance = verified.command.deployment_instance_id
        lock = self._lifecycle_lock(instance)
        held = False

        async def enter_instance() -> None:
            nonlocal held
            # A newer signed command supersedes a recovery still waiting on the venue;
            # a stop must not queue behind every remaining recovery attempt.
            await self._preempt_recovery(instance)
            await lock.acquire()
            held = True

        try:
            # A background stop can hold the instance for as long as a stop takes;
            # the delivery is kept alive while it waits, or it would be redelivered.
            await self._with_heartbeat(delivery, enter_instance())
            return await self._process_held(delivery, intake, verified)
        finally:
            if held:
                lock.release()

    async def _process_held(
        self,
        delivery: InboundCommandDelivery,
        intake: CommandIntakeResult,
        verified: VerifiedRunnerCommand,
    ) -> RunnerCommandRuntimeResult:
        instance = verified.command.deployment_instance_id
        try:
            pending = await self._durability.load_refusal_pending_stop(instance)
        except Exception as error:  # noqa: BLE001 - reported and redelivered
            _slog.error(
                "refusal_pending_stop_unreadable",
                deployment_instance_id=str(instance),
                generation=verified.command.generation,
                error_type=type(error).__name__,
            )
            await delivery.nak(delay=self._policy.backoff_for(delivery.delivered_count))
            return RunnerCommandRuntimeResult(
                status=RunnerCommandRuntimeStatus.RETRY_SCHEDULED,
                intake=intake,
                reason_code=_reason_code("refusal_pending_stop_unreadable", error),
            )
        pending_outcome: CommandTerminalOutcome | None = None
        pending_reason = intake.reason_code
        if intake.status is CommandIntakeStatus.PENDING_STOPPED_OUTCOME:
            pending_outcome = intake.pending_outcome
            if (
                pending_outcome
                not in {
                    CommandTerminalOutcome.CONFLICT,
                    CommandTerminalOutcome.RETRY_EXHAUSTED,
                }
                or pending_reason is None
            ):
                raise RuntimeError("pending stopped outcome lost its outcome or reason")
        if pending is not None:
            if _same_command(pending.verified, verified):
                # A redelivery can outlive the task that owned the original conflict.
                if pending.outcome == "conflict":
                    self.resume_pending_conflict(pending)
                await delivery.ack()
                return RunnerCommandRuntimeResult(
                    status=RunnerCommandRuntimeStatus.DEFERRED_AWAITING_REFUSAL_STOP,
                    intake=intake,
                    reason_code="refusal_stop_pending",
                )
            # A command takes the kept refusal over only once it can stand in for it:
            # one that is the desired command now, or a refusal the store would commit.
            # A refusal of a command that never became desired cannot be signed, and
            # taking over for it would leave the node with nobody stopping it.
            if pending_outcome is not None and not await self._refusal_committable(
                verified, pending_outcome.value, reject_if_applied=True, delivery=delivery
            ):
                return RunnerCommandRuntimeResult(
                    status=RunnerCommandRuntimeStatus.RETRY_SCHEDULED,
                    intake=intake,
                    reason_code="refusal_unsigned",
                )
            try:
                await self._hand_pending_stop_over(pending, verified)
            except Exception as error:  # noqa: BLE001 - reported and redelivered
                _slog.error(
                    "refusal_pending_stop_handover_failed",
                    deployment_instance_id=str(instance),
                    refused_generation=pending.verified.command.generation,
                    generation=verified.command.generation,
                    error_type=type(error).__name__,
                )
                await delivery.nak(delay=self._policy.backoff_for(delivery.delivered_count))
                return RunnerCommandRuntimeResult(
                    status=RunnerCommandRuntimeStatus.RETRY_SCHEDULED,
                    intake=intake,
                    reason_code=_reason_code("refusal_pending_stop_handover_failed", error),
                )
        if pending_outcome is not None and pending_reason is not None:
            return await self._refuse_delivered(
                delivery, intake, verified, pending_reason, outcome=pending_outcome.value
            )
        return await self._apply_verified(delivery, intake, verified)

    async def _apply_verified(
        self,
        delivery: InboundCommandDelivery,
        intake: Any,
        verified: VerifiedRunnerCommand,
    ) -> RunnerCommandRuntimeResult:
        activated: ActivatedStrategyArtifact | ActivatedDevelopmentStrategyArtifact | None
        ready: EngineReadyReceipt | None
        binding_gap = self._capability_binding(verified)
        if binding_gap is not None:
            return await self._defer_awaiting_binding(delivery, intake, verified, binding_gap)
        try:
            if verified.command.lifecycle_state == "running":
                _prepared, activated, ready = await self._with_heartbeat(
                    delivery,
                    self._resolve_activate_apply(delivery.delivery_id, verified),
                )
            else:
                activated = None
                ready = None
                await self._apply_non_running_supervised(delivery, verified)
        except RuntimeStopEvidencePending:
            self.schedule_recovery(verified)
            await delivery.ack()
            return RunnerCommandRuntimeResult(
                status=RunnerCommandRuntimeStatus.DEFERRED_AWAITING_STOP_EVIDENCE,
                intake=intake,
                reason_code="papertrade_stop_evidence_pending",
            )
        except Exception as error:  # noqa: BLE001 - classified below, never swallowed
            if isinstance(error, EngineStopIncomplete):
                self._report_stop_incomplete(
                    verified, error, delivered_count=delivery.delivered_count
                )
            failure = _classify_failure(error)
            if failure.kind is _FailureKind.REFUSED:
                return await self._terminal_rejection(
                    delivery, intake, verified, failure.reason_code
                )
            if failure.kind is _FailureKind.QUARANTINED:
                await delivery.term()
                return RunnerCommandRuntimeResult(
                    status=RunnerCommandRuntimeStatus.TERMINAL_QUARANTINED,
                    intake=intake,
                    reason_code=failure.reason_code,
                )
            if failure.kind is _FailureKind.UNEXPECTED:
                logger.exception(
                    "runner command apply failed",
                    extra={
                        "delivery_id": delivery.delivery_id,
                        "deployment_instance_id": str(verified.command.deployment_instance_id),
                        "generation": verified.command.generation,
                    },
                )
            return await self._retry_or_exhaust(delivery, intake, verified, failure.reason_code)

        await delivery.ack()
        return RunnerCommandRuntimeResult(
            status=RunnerCommandRuntimeStatus.APPLIED_ACKED,
            intake=intake,
            activation_id=activated.activation_id if activated is not None else None,
            ready_receipt=ready,
        )

    def schedule_recovery(
        self,
        verified: VerifiedRunnerCommand,
        *,
        after: asyncio.Task[None] | None = None,
        before_running: Callable[[str], Awaitable[bool]] | None = None,
    ) -> asyncio.Task[None]:
        """Recover one durable command in the background.

        Recovery waits for the engine, which waits for the venue. Running it here
        instead of inline lets a restarted runner become ready, report and take
        commands while a venue is unreachable, and keeps one deployment that
        cannot recover from stopping the others. With ``after`` it starts once
        that recovery has finished, however it finished.
        """

        instance = verified.command.deployment_instance_id
        existing = self._recoveries.get(instance)
        if existing is not None and not existing.done():
            existing.cancel()
        task = asyncio.create_task(
            self._recover_in_background(verified, after=after, before_running=before_running),
            name=f"runner-recovery-{instance}",
        )
        self._recoveries[instance] = task
        task.add_done_callback(lambda done: self._forget_recovery(instance, done))
        return task

    def schedule_recoveries(
        self,
        verified_commands: Sequence[VerifiedRunnerCommand],
        *,
        before_running: Callable[[str], Awaitable[bool]] | None = None,
    ) -> None:
        """Recover durable commands, using a single queue for engine slot holders.

        An engine that runs one node per process can recover only one instance;
        recovering running commands concurrently makes the outcome a race. They
        are recovered in the order given (the daemon puts applied instances
        before recorded ones), so the first that starts holds the node and each
        later one is refused as occupied and reported. Without that limit they
        recover concurrently, as before. A live Papertrade STOP can start a
        drain-only node for the original journal, so it shares the queue.
        Other non-running commands do not take a node.
        """

        previous: asyncio.Task[None] | None = None
        for verified in verified_commands:
            command = verified.command
            papertrade_stop = False
            if command.lifecycle_state == "stopped" and command.trading_mode == "live":
                config = command.deployment_spec.get("execution_config")
                papertrade_stop = (
                    isinstance(config, dict) and config.get("connector") == "papertrade"
                )
            takes_slot = command.lifecycle_state == "running" or papertrade_stop
            if self._node_capacity is None or not takes_slot:
                self.schedule_recovery(verified, before_running=before_running)
                continue
            previous = self.schedule_recovery(
                verified, after=previous, before_running=before_running
            )

    def recovery_in_progress(self, instance: object) -> bool:
        task = self._recoveries.get(instance)
        return task is not None and not task.done()

    async def recoveries_settled(self) -> None:
        await asyncio.gather(*tuple(self._recoveries.values()), return_exceptions=True)

    async def close_recoveries(self) -> None:
        tasks = tuple(self._recoveries.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _forget_recovery(self, instance: object, task: asyncio.Task[None]) -> None:
        if self._recoveries.get(instance) is task:
            del self._recoveries[instance]

    def _lifecycle_lock(self, instance: object) -> asyncio.Lock:
        lock = self._lifecycle_locks.get(instance)
        if lock is None:
            lock = self._lifecycle_locks[instance] = asyncio.Lock()
        return lock

    async def _preempt_recovery(self, instance: object) -> None:
        task = self._recoveries.get(instance)
        if task is None or task.done() or task is asyncio.current_task():
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _recover_in_background(
        self,
        verified: VerifiedRunnerCommand,
        *,
        after: asyncio.Task[None] | None = None,
        before_running: Callable[[str], Awaitable[bool]] | None = None,
    ) -> None:
        if after is not None:
            # ``wait`` rather than ``gather``: cancelling this recovery must not
            # cancel the one it is waiting for.
            await asyncio.wait({after})
        instance = verified.command.deployment_instance_id
        # A queued stop must be able to cancel this task without waiting on
        # the lifecycle lock. Locally pending stops need no permission to run.
        if before_running is not None and verified.command.lifecycle_state == "running":
            if not await before_running(verified.command.trading_mode):
                _slog.error(
                    "durable_command_recovery_skipped",
                    deployment_instance_id=str(instance),
                    generation=verified.command.generation,
                    reason="startup_control_history_unavailable",
                )
                return
        attempt = 1
        while True:
            async with self._lifecycle_lock(instance):
                try:
                    await self.recover(verified)
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - one deployment must not end the runner
                    if isinstance(exc, EngineStopIncomplete):
                        self._report_stop_incomplete(
                            verified, exc, delivered_count=None, recovery_attempt=attempt
                        )
                    retry_in = self._recovery_retry_delay(verified, exc, attempt)
                    if retry_in is None:
                        await self._report_recovery_failure(verified, exc)
                        return
            # The back-off is waited outside the lock: a newer command for the
            # instance cancels this recovery and must not queue behind it.
            await asyncio.sleep(retry_in)
            attempt += 1
        _slog.info(
            "durable_command_recovered",
            deployment_instance_id=str(instance),
            generation=verified.command.generation,
            lifecycle_state=str(verified.command.lifecycle_state),
            attempt=attempt,
        )

    def _recovery_retry_delay(
        self,
        verified: VerifiedRunnerCommand,
        error: Exception,
        attempt: int,
    ) -> float | None:
        """Seconds until a failed recovery is tried again, or None when it is not.

        A recovery has no delivery that could be redelivered, so a failure that
        may pass is retried in place on the schedule a delivered command gets:
        as many attempts as deliveries, with the same back-off. A refusal, a
        quarantine, a superseded or an unsignable outcome is final at once.
        """

        if isinstance(error, RunnerStateSupersededError | RunnerFactContractError):
            return None
        if isinstance(error, RuntimeStopEvidencePending):
            remaining = error.retry_until - time.time()
            if remaining <= 0:
                return None
            # The ordinary delivery backoff can exceed the signed exit reserve
            # for a position that fills shortly before the opening deadline.
            return min(remaining, self._policy.backoff_for(attempt), 1.0)
        failure = _classify_failure(error)
        if failure.kind not in _MAY_PASS:
            return None
        if attempt >= self._policy.max_deliver:
            return None
        retry_in = self._policy.backoff_for(attempt)
        if failure.kind is _FailureKind.UNEXPECTED:
            logger.exception(
                "runner command recovery failed",
                extra={
                    "deployment_instance_id": str(verified.command.deployment_instance_id),
                    "generation": verified.command.generation,
                },
            )
        _slog.warning(
            "durable_command_recovery_retry_scheduled",
            deployment_instance_id=str(verified.command.deployment_instance_id),
            generation=verified.command.generation,
            lifecycle_state=str(verified.command.lifecycle_state),
            attempt=attempt,
            max_attempts=self._policy.max_deliver,
            retry_in_seconds=retry_in,
            reason_code=failure.reason_code,
            **self._after_last_attempt(verified, attempt),
            **_failure_detail(error, failure),
        )
        return retry_in

    def _after_last_attempt(self, verified: VerifiedRunnerCommand, attempt: int) -> dict[str, Any]:
        """When the last attempt is due, and what a start that fails then leaves behind."""

        if verified.command.lifecycle_state != "running":
            return {}
        return {
            "last_attempt_in_seconds": self._policy.waits_before_last(attempt),
            "consequence": UNWATCHED_AFTER_LAST_ATTEMPT,
        }

    async def _report_recovery_failure(
        self,
        verified: VerifiedRunnerCommand,
        error: Exception,
    ) -> None:
        """Say how a recovery ended, with the same classification as a command.

        A refusal is committed as a final outcome and signed as a lifecycle
        RunnerFact, as it would have been for the command itself; an engine
        quarantine was already committed and signed by the lifecycle supervisor.
        A start that was still failing for a reason that may pass after its last
        attempt is refused as exhausted, as a delivered command is. A stop, pause
        or archive in that state is logged and kept for the next restart: the
        instance was not started by this process, and dropping the command would
        lose the outcome it still owes.
        """

        instance = str(verified.command.deployment_instance_id)
        lifecycle_state = str(verified.command.lifecycle_state)
        if isinstance(error, RunnerStateSupersededError):
            # A newer command for the instance arrived after this one was listed
            # for recovery; the newer one owns the instance and this one has no
            # outcome to report. Nothing was done to the engine.
            _slog.warning(
                "durable_command_recovery_superseded",
                deployment_instance_id=instance,
                generation=verified.command.generation,
                lifecycle_state=lifecycle_state,
            )
            return
        if isinstance(error, RunnerFactContractError):
            # The outcome cannot be signed for the instance. It stays recorded and
            # is recovered again by the next restart.
            _slog.error(
                "durable_command_recovery_unsigned",
                deployment_instance_id=instance,
                generation=verified.command.generation,
                lifecycle_state=lifecycle_state,
                binding_gap=str(error),
            )
            return
        failure = _classify_failure(error)
        if failure.kind is _FailureKind.REFUSED:
            reason_code = failure.reason_code
        elif failure.kind in _MAY_PASS and lifecycle_state == "running":
            reason_code = f"retry_exhausted:{failure.reason_code}"
        else:
            _slog.warning(
                "durable_command_recovery_failed",
                deployment_instance_id=instance,
                generation=verified.command.generation,
                lifecycle_state=lifecycle_state,
                reason_code=str(error) if failure.kind is _FailureKind.QUARANTINED else None,
                **_failure_detail(error, failure),
            )
            if lifecycle_state == "running":
                report_left_unwatched(_slog, verified, str(error))
            return

        async def commit_refusal() -> None:
            await self._engine_lifecycle.commit_refusal(
                delivery_id=_recovery_delivery_id(verified),
                verified=verified,
                reason_code=reason_code,
            )

        status = await self._settle_stopped_outcome(
            verified=verified,
            outcome="retry_exhausted",
            reason_code=reason_code,
            delivery_id=_recovery_delivery_id(verified),
            sign=commit_refusal,
            reject_if_applied=False,
        )
        if status is RunnerCommandRuntimeStatus.DEFERRED_AWAITING_REFUSAL_STOP:
            # Its node could not be stopped; a background stop signs it later.
            return
        if status is not RunnerCommandRuntimeStatus.TERMINAL_REJECTED:
            _slog.error(
                "durable_command_recovery_refusal_unrecorded",
                deployment_instance_id=instance,
                generation=verified.command.generation,
                reason_code=reason_code,
                status=status.value,
            )
            return
        _slog.warning(
            "durable_command_recovery_refused",
            deployment_instance_id=instance,
            generation=verified.command.generation,
            reason_code=reason_code,
            **_failure_detail(error, failure),
        )
        if lifecycle_state == "running":
            report_left_unwatched(_slog, verified, reason_code)

    async def recover(self, verified: VerifiedRunnerCommand) -> EngineReadyReceipt | None:
        """Restore one durable command without an inbound ACK boundary.

        A running command restores its engine and returns the ready receipt. A
        command that stops, pauses or archives the instance is applied as it
        would have been on delivery and returns None; one kept while its
        instance was unbound was never started by this process, so the stop is
        a no-op and the outcome is committed and signed. Supervision is left
        alone: if a newer generation owns the instance, the lease refuses this
        command before the engine is touched.
        """

        if verified.command.lifecycle_state != "running":
            await self._engine_lifecycle.apply_non_running(
                delivery_id=_recovery_delivery_id(verified),
                verified=verified,
            )
            return None
        _prepared, _activated, ready = await self._resolve_activate_apply(
            _recovery_delivery_id(verified),
            verified,
            initial_reconciliation_backfill=False,
            entry="startup_recovery",
        )
        return ready

    async def _resolve_activate_apply(
        self,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        *,
        initial_reconciliation_backfill: bool = True,
        entry: Entry = "delivery",
    ) -> tuple[
        PreparedStrategyArtifact | PreparedDevelopmentStrategyArtifact,
        ActivatedStrategyArtifact | ActivatedDevelopmentStrategyArtifact,
        EngineReadyReceipt,
    ]:
        self._require_node_capacity(verified)
        runtime_spec_model = verified.command.to_runtime_spec()
        runtime_spec = runtime_spec_model.model_dump(mode="python")
        if runtime_spec.get("connector") == "papertrade":
            if self._papertrade_opening_verifier is None:
                raise EngineLifecycleBlocked("Papertrade host handoff verifier is unavailable")
            await self._papertrade_opening_verifier(verified)
        if verified.command.is_development_source:
            development_artifact_runtime = self._development_artifact_runtime
            if development_artifact_runtime is None:
                raise DevelopmentArtifactRuntimeBlocked(
                    "development artifact runtime is not composed"
                )
            prepared = await development_artifact_runtime.prepare(
                deployment_instance_id=verified.command.deployment_instance_id,
            )
            await self._refuse_live_toolkit_mismatch(delivery_id, verified, prepared)
            activated = await development_artifact_runtime.activate(
                prepared,
                loader=self._entry_point_loader,
            )
            artifact_policy_id = prepared.receipt.artifact_policy_id
        else:
            resolved = await self._release_resolver.resolve(verified)
            artifact_runtime = self._artifact_runtime
            if artifact_runtime is None:
                raise StrategyReleaseResolutionUnavailable(
                    "production StrategyRelease runtime is not composed"
                )
            prepared = await artifact_runtime.prepare(
                deployment_instance_id=verified.command.deployment_instance_id,
                release_authority=resolved.release_authority,
                release_statement_bytes=resolved.release_statement_bytes,
                detached_bundle_path=resolved.detached_bundle_path,
                member_paths=resolved.member_paths,
                verified_at=resolved.verified_at,
            )
            await self._refuse_live_toolkit_mismatch(delivery_id, verified, prepared)
            activated = await artifact_runtime.activate(
                prepared,
                loader=self._entry_point_loader,
            )
            artifact_policy_id = prepared.receipt.runner_local_policy_decision.policy_id
        credential = await self._credential_resolver.resolve(
            verified,
            runtime_spec_model.credential_scope,
        )
        # The signed command timestamp is the earliest authoritative boundary
        # for a fresh runtime's first independent venue-ledger snapshot. A
        # startup recovery must not replay the full deployment history into a
        # later reconciliation period; an absent boundary stays fail-closed.
        runtime_spec["reconciliation_coverage_started_at"] = (
            verified.command.issued_at if initial_reconciliation_backfill else None
        )
        earlier = await self._suspend_engine_supervision(verified.command.deployment_instance_id)
        try:
            ready = await self._engine_lifecycle.apply(
                delivery_id=delivery_id,
                verified=verified,
                runtime_spec=runtime_spec,
                credential=credential,
                artifact=activated,
                artifact_policy_id=artifact_policy_id,
                entry=entry,
            )
        except Exception:
            # Whatever failed, an earlier generation whose node still runs goes back
            # under supervision until the command either passes or is refused for
            # good; a refusal stops it before it is signed (_terminal_rejection).
            self._resume_earlier_generation(earlier, verified)
            raise
        self._start_engine_supervision(
            delivery_id=delivery_id,
            verified=verified,
            runtime_spec=runtime_spec,
            credential=credential,
            artifact=activated,
            artifact_policy_id=artifact_policy_id,
        )
        return prepared, activated, ready

    async def _refuse_live_toolkit_mismatch(
        self,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        prepared: PreparedStrategyArtifact | PreparedDevelopmentStrategyArtifact,
    ) -> None:
        """On live, refuse before activation a strategy not built against this image.

        Activation imports the strategy and constructs it once, so judging here,
        with the verified build identity and nothing of the strategy loaded, is
        what keeps its code from running on another toolkit or engine. The
        refusal is the lifecycle's own quarantine: final, with the toolkit reason,
        and no restart. Testnet and sandbox go on; the host warns there.
        """

        if verified.command.trading_mode != "live":
            return
        toolkit = judge(build_identity_of_prepared(prepared), self._runtime_toolkit_identity())
        reason = toolkit.refusal_reason()
        if reason is None:
            return
        _slog.warning(
            "runtime_toolkit_refused_before_activation",
            deployment_instance_id=str(verified.command.deployment_instance_id),
            generation=verified.command.generation,
            reason_code=reason,
            **toolkit.summary(),
        )
        await self._refuse_before_activation(delivery_id, verified, reason)

    async def _refuse_before_activation(
        self, delivery_id: str, verified: VerifiedRunnerCommand, reason_code: str
    ) -> None:
        """Quarantine a command refused before activation, its predecessor unsupervised first.

        A running generation of the instance may still be supervised here. Its
        watcher is cancelled before the lifecycle stops the node, as on the other
        paths that touch the engine, so it cannot wake on that stop and act on
        the instance; this does not rely on the newer command having reached the
        store first.
        """

        await self._cancel_engine_supervision(verified.command.deployment_instance_id)
        await self._engine_lifecycle.refuse_before_activation(
            delivery_id=delivery_id, verified=verified, reason_code=reason_code
        )

    def _require_node_capacity(self, verified: VerifiedRunnerCommand) -> None:
        """Refuse before anything is resolved, activated or imported.

        A runner whose engine runs one node at a time cannot take a second
        instance while the first is held: the refusal is final for the command.
        A holder that is already being stopped frees the node shortly, so that
        command is retried. A new generation of the holding instance itself is
        the ordinary replacement path and proceeds.
        """

        capacity = self._node_capacity
        if capacity is None:
            return
        holder = capacity.node_holder()
        instance = str(verified.command.deployment_instance_id)
        if holder is None or holder.deployment_instance_id == instance:
            return
        _slog.warning(
            "runner_command_engine_node_held",
            deployment_instance_id=instance,
            generation=verified.command.generation,
            holder_deployment_instance_id=holder.deployment_instance_id,
            holder_releasing=holder.releasing,
        )
        if holder.releasing:
            raise RunnerEngineReleasing(holder.deployment_instance_id)
        raise RunnerEngineOccupied(holder.deployment_instance_id)

    def _start_engine_supervision(
        self,
        *,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        runtime_spec: dict[str, Any],
        credential: dict[str, Any],
        artifact: ActivatedStrategyArtifact | ActivatedDevelopmentStrategyArtifact,
        artifact_policy_id: str | None,
    ) -> None:
        instance_id = verified.command.deployment_instance_id
        context: dict[str, Any] = {
            "delivery_id": delivery_id,
            "verified": verified,
            "runtime_spec": runtime_spec,
            "credential": credential,
            "artifact": artifact,
            "artifact_policy_id": artifact_policy_id,
        }
        task = asyncio.create_task(
            self._supervise_running_engine(**context),
            name=(f"runner-engine-supervision:{instance_id}:{verified.command.generation}"),
        )
        self._engine_supervisions[instance_id] = task
        # Kept with the task so that a replacement refused before it touched the
        # running engine can put that engine back under supervision.
        self._engine_supervision_contexts[instance_id] = context
        task.add_done_callback(
            lambda completed, instance=instance_id: self._on_engine_supervision_done(
                instance,
                completed,
            )
        )

    def running_deployment(self, instance: UUID) -> RunningDeployment | None:
        """What runs under this instance in this process, or None."""
        return next(
            (
                row
                for row in self.running_deployments()
                if row.verified.command.deployment_instance_id == instance
            ),
            None,
        )

    def running_deployments(self) -> tuple[RunningDeployment, ...]:
        return tuple(
            RunningDeployment(row["verified"], row["runtime_spec"], row["credential"])
            for row in self._engine_supervision_contexts.values()
        )

    @asynccontextmanager
    async def holding(self, instance: UUID) -> AsyncIterator[bool]:
        """Keep starts and stops of this instance out; False, at once, while one is under way."""
        lock = self._lifecycle_lock(instance)
        if lock.locked():
            yield False
            return
        async with lock:
            yield True

    def supervised_live_commands(self) -> tuple[VerifiedRunnerCommand, ...]:
        """The live deployments that run in this process now."""

        return tuple(
            context["verified"]
            for context in self._engine_supervision_contexts.values()
            if context["verified"].command.trading_mode == "live"
        )

    async def _supervise_running_engine(self, **context: Any) -> None:
        while True:
            recovered = await self._engine_lifecycle.supervise_once(**context)
            if recovered is None:
                return

    async def _cancel_engine_supervision(self, instance_id: object) -> None:
        await self._suspend_engine_supervision(instance_id)

    async def _suspend_engine_supervision(self, instance_id: object) -> dict[str, Any] | None:
        """Cancel the instance's supervision and return what it supervised, if anything."""

        task = self._engine_supervisions.pop(instance_id, None)
        context = self._engine_supervision_contexts.pop(instance_id, None)
        if task is None:
            return None
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return context

    def _node_holder(self, instance_id: object) -> EngineNodeHolder | None | _NoCapacity:
        """The engine's own account of a node of this instance.

        The holder when the instance holds the node, None when it does not, and
        NO_CAPACITY when the engine does not report its node (the sandbox
        simulator): then a stop that returned is the only evidence there is.
        """

        capacity = self._node_capacity
        if capacity is None:
            return NO_CAPACITY
        holder = capacity.node_holder()
        if holder is None or holder.deployment_instance_id != str(instance_id):
            return None
        return holder

    def _instance_has_running_node(self, instance_id: object) -> bool:
        holder = self._node_holder(instance_id)
        if holder is NO_CAPACITY:
            return instance_id in self._engine_supervisions
        return holder is not None

    def _resume_supervision(self, context: dict[str, Any] | None) -> None:
        """Put a suspended supervision back while the node it watched still runs.

        Only for the node of that very generation: a newer generation's node left
        running by a failed start is reported instead, since watching it with the
        earlier generation's authority would fail and end the runner.
        """

        if context is None:
            return
        verified = context["verified"]
        instance_id = verified.command.deployment_instance_id
        holder = self._node_holder(instance_id)
        if holder is None:
            return
        if (
            isinstance(holder, EngineNodeHolder)
            and holder.generation is not None
            and holder.generation != verified.command.generation
        ):
            _slog.error(
                "replacement_node_unsupervised",
                deployment_instance_id=str(instance_id),
                supervised_generation=verified.command.generation,
                node_generation=holder.generation,
            )
            return
        self._start_engine_supervision(**context)

    def _resume_earlier_generation(
        self, earlier: dict[str, Any] | None, verified: VerifiedRunnerCommand
    ) -> None:
        """Put the earlier generation back under supervision after a failed replacement.

        A failure before the lifecycle stopped the earlier engine leaves it running,
        and it is never left unsupervised; a node that is gone, or that is now the
        replacement's, is not watched as the earlier generation.
        """

        if earlier is None or earlier["verified"].command.generation >= verified.command.generation:
            return
        if self._engine_lifecycle.stopped_earlier_generation_for(verified):
            # This command's apply already stopped the earlier generation: a node of
            # the instance now is the replacement's, even when the engine cannot
            # name its generation. It is left unsupervised and reported.
            holder = self._node_holder(verified.command.deployment_instance_id)
            if isinstance(holder, EngineNodeHolder):
                _slog.error(
                    "replacement_node_unsupervised",
                    deployment_instance_id=str(verified.command.deployment_instance_id),
                    supervised_generation=earlier["verified"].command.generation,
                    node_generation=holder.generation,
                    reason="earlier_generation_stopped",
                )
            return
        self._resume_supervision(earlier)

    def _report_stop_incomplete(
        self,
        verified: VerifiedRunnerCommand,
        error: EngineStopIncomplete,
        *,
        delivered_count: int | None,
        recovery_attempt: int | None = None,
    ) -> None:
        """Report which command could not stop the node.

        The command is retried, and from the local exhaustion boundary kept with a
        background stop; until then nothing outside the runner would show it.
        """

        lifecycle_state = str(verified.command.lifecycle_state)
        _slog.error(
            "engine_stop_incomplete",
            deployment_instance_id=str(verified.command.deployment_instance_id),
            generation=verified.command.generation,
            command_kind="start_cleanup"
            if error.cleanup
            else {"paused": "pause", "archived": "archive", "stopped": "stop"}.get(
                lifecycle_state, "replacement"
            ),
            reason_code=error.reason_code,
            delivered_count=delivered_count,
            recovery_attempt=recovery_attempt,
        )

    async def _apply_non_running_supervised(
        self, delivery: InboundCommandDelivery, verified: VerifiedRunnerCommand
    ) -> None:
        # Ending a supervision that is restarting the engine stops what it deployed,
        # which can outlast the delivery's acknowledgement deadline.
        earlier = await self._with_heartbeat(
            delivery,
            self._suspend_engine_supervision(verified.command.deployment_instance_id),
        )
        try:
            await self._with_heartbeat(
                delivery,
                self._engine_lifecycle.apply_non_running(
                    delivery_id=delivery.delivery_id,
                    verified=verified,
                ),
            )
        except RuntimeStopEvidencePending:
            raise
        except Exception:
            # A stop, pause or archive that failed leaves the node it was to stop
            # running: it stays supervised until the command passes or is refused.
            self._resume_earlier_generation(earlier, verified)
            raise

    async def _stop_node_for_refusal(
        self, verified: VerifiedRunnerCommand, delivery: InboundCommandDelivery | None
    ) -> str | None:
        """Stop any node of the instance; None once none runs, else why not.

        The stop is bounded by the lifecycle and, for a delivery, renews it while
        it runs. It failed when it raised or timed out, when the engine left the
        node to a background reap, or when the engine still reports the node.
        """

        instance_id = verified.command.deployment_instance_id
        retire = getattr(self._engine_lifecycle, "retire_signed_stop", None)
        if retire is not None:
            try:
                retire(str(instance_id))
            except EngineStopIncomplete as error:
                return error.reason_code
        if self._node_holder(instance_id) is None:
            return None
        stop = self._engine_lifecycle.stop_replaced_generation(verified)
        try:
            reaped = await (self._with_heartbeat(delivery, stop) if delivery is not None else stop)
        except Exception as error:  # noqa: BLE001 - a failed stop is reported and retried
            return type(error).__name__
        if not reaped:
            return "node_still_reaping"
        if self._node_holder(instance_id) not in (None, NO_CAPACITY):
            return "node_still_held"
        return None

    async def _settle_stopped_outcome(
        self,
        *,
        verified: VerifiedRunnerCommand,
        outcome: str,
        reason_code: str,
        delivery_id: str,
        sign: Callable[[], Awaitable[Any]],
        delivery: InboundCommandDelivery | None = None,
        reject_if_applied: bool = True,
    ) -> RunnerCommandRuntimeStatus:
        """The one way a refusal that says the instance is stopped is signed.

        Every such refusal (a command refused or exhausted, whatever its lifecycle
        state, a conflict, an exhausted intake, a refused startup recovery) is
        signed only once the engine reports no node of the instance. In order:
        a refusal the store could not commit stops nothing; the instance's
        supervision ends; any node of the instance is stopped and checked; then
        the refusal is signed. A stop that fails leaves the refusal unsigned and
        the node supervised again: below the local exhaustion boundary the
        delivery is retried, from it (or without a delivery) the refusal is kept
        durably, the delivery acknowledged, and a background stop takes over.

        Returns TERMINAL_REJECTED once signed (a delivery is then terminated),
        RETRY_SCHEDULED when the delivery was retried or the refusal could not be
        kept, and DEFERRED_AWAITING_REFUSAL_STOP when it was kept.
        """

        instance_id = verified.command.deployment_instance_id
        fields = {
            "deployment_instance_id": str(instance_id),
            "generation": verified.command.generation,
            "outcome": outcome,
        }
        if not await self._refusal_committable(
            verified, outcome, reject_if_applied=reject_if_applied, delivery=delivery
        ):
            return RunnerCommandRuntimeStatus.RETRY_SCHEDULED
        # Ending a supervision that is restarting the engine stops what it deployed,
        # which can outlast the delivery's acknowledgement deadline.
        suspend = self._suspend_engine_supervision(instance_id)
        earlier = await (
            self._with_heartbeat(delivery, suspend) if delivery is not None else suspend
        )
        failure = await self._stop_node_for_refusal(verified, delivery)
        if failure is not None:
            running = self._node_holder(instance_id)
            self._resume_supervision(earlier)
            if delivery is not None and delivery.delivered_count < self._policy.max_deliver:
                _slog.error(
                    "replaced_generation_stop_failed",
                    **fields,
                    error_type=failure,
                    delivered_count=delivery.delivered_count,
                )
                await delivery.nak(delay=self._policy.backoff_for(delivery.delivered_count))
                return RunnerCommandRuntimeStatus.RETRY_SCHEDULED
            _slog.error(
                "replaced_generation_stop_stuck",
                **fields,
                error_type=failure,
                delivered_count=delivery.delivered_count if delivery is not None else None,
            )
            running_verified = earlier["verified"] if earlier is not None else None
            return await self._keep_refusal_pending(
                verified=verified,
                outcome=outcome,
                reason_code=reason_code,
                delivery_id=delivery_id,
                sign=sign,
                stage="stop",
                delivery=delivery,
                reject_if_applied=reject_if_applied,
                running_generation=(
                    running.generation
                    if isinstance(running, EngineNodeHolder) and running.generation is not None
                    else (running_verified.command.generation if running_verified else None)
                ),
                running_command_fingerprint=(
                    running_verified.command_fingerprint if running_verified else None
                ),
            )
        try:
            await sign()
        except RunnerFactContractError as error:
            # The node is stopped, but the refusal cannot be signed for the instance
            # yet. Acknowledging it silently would leave the last signed fact saying
            # the instance runs: it is kept, and signed by the background task.
            _slog.error("refusal_signing_failed", **fields, binding_gap=str(error))
            return await self._keep_refusal_pending(
                verified=verified,
                outcome=outcome,
                reason_code=reason_code,
                delivery_id=delivery_id,
                sign=sign,
                stage="sign",
                delivery=delivery,
                reject_if_applied=reject_if_applied,
            )
        except Exception as error:  # noqa: BLE001 - reported and retried
            _slog.error("refusal_signing_failed", **fields, error_type=type(error).__name__)
            if delivery is not None:
                await delivery.nak(delay=self._policy.backoff_for(delivery.delivered_count))
                return RunnerCommandRuntimeStatus.RETRY_SCHEDULED
            return await self._keep_refusal_pending(
                verified=verified,
                outcome=outcome,
                reason_code=reason_code,
                delivery_id=delivery_id,
                sign=sign,
                stage="sign",
                delivery=None,
                reject_if_applied=reject_if_applied,
            )
        if delivery is not None:
            await delivery.term()
        return RunnerCommandRuntimeStatus.TERMINAL_REJECTED

    async def _refusal_committable(
        self,
        verified: VerifiedRunnerCommand,
        outcome: str,
        *,
        reject_if_applied: bool,
        delivery: InboundCommandDelivery | None,
    ) -> bool:
        """Whether the store would commit this refusal now; if not, say so and retry it.

        A refusal the store would refuse stops nothing: the stop could not be undone.
        """

        try:
            await self._durability.check_terminal_outcome_committable(
                verified=verified, outcome=outcome, reject_if_applied=reject_if_applied
            )
        except Exception as error:  # noqa: BLE001 - nothing is stopped for it
            _slog.error(
                "refusal_not_committable",
                deployment_instance_id=str(verified.command.deployment_instance_id),
                generation=verified.command.generation,
                outcome=outcome,
                error_type=type(error).__name__,
            )
            if delivery is not None:
                await delivery.nak(delay=self._policy.backoff_for(delivery.delivered_count))
            return False
        return True

    async def _keep_refusal_pending(
        self,
        *,
        verified: VerifiedRunnerCommand,
        outcome: str,
        reason_code: str,
        delivery_id: str,
        sign: Callable[[], Awaitable[Any]],
        stage: str,
        delivery: InboundCommandDelivery | None,
        reject_if_applied: bool,
        running_generation: int | None = None,
        running_command_fingerprint: str | None = None,
    ) -> RunnerCommandRuntimeStatus:
        """Keep the refusal durably, end its delivery, and start its background stop.

        No fact is signed. The delivery is acknowledged rather than retried: the
        control plane allows one unacknowledged command per runner, so retrying it
        would hold back every later command, a stop or an archive included.
        """

        attempts = delivery.delivered_count if delivery is not None else 1
        try:
            await self._durability.record_refusal_pending_stop(
                delivery_id=delivery_id,
                verified=verified,
                outcome=outcome,
                reason_code=reason_code,
                stage=stage,
                attempts=max(1, attempts),
                running_generation=running_generation,
                running_command_fingerprint=running_command_fingerprint,
            )
        except Exception as error:  # noqa: BLE001 - reported and redelivered
            _slog.error(
                "refusal_pending_stop_unrecorded",
                deployment_instance_id=str(verified.command.deployment_instance_id),
                generation=verified.command.generation,
                error_type=type(error).__name__,
            )
            if delivery is not None:
                await delivery.nak(delay=self._policy.backoff_for(delivery.delivered_count))
            return RunnerCommandRuntimeStatus.RETRY_SCHEDULED
        self._start_pending_stop(
            verified=verified,
            sign=sign,
            attempts=max(1, attempts),
            reject_if_applied=reject_if_applied,
        )
        if delivery is not None:
            await delivery.ack()
        return RunnerCommandRuntimeStatus.DEFERRED_AWAITING_REFUSAL_STOP

    def resume_pending_conflict(self, pending: RefusalPendingStop) -> None:
        """Own a durable conflict before intake starts or while holding its instance lock."""

        if pending.outcome != "conflict":
            raise ValueError("only a kept conflict survives restart")
        if self.pending_stop_in_progress(pending.verified.command.deployment_instance_id):
            return

        async def sign() -> None:
            await self._durability.commit_verified_terminal_outcome(
                delivery_id=pending.delivery_id,
                verified=pending.verified,
                outcome="conflict",
                reason_code=pending.reason_code,
            )

        self._start_pending_stop(
            verified=pending.verified,
            sign=sign,
            attempts=pending.attempts,
            reject_if_applied=True,
        )

    def _start_pending_stop(
        self,
        *,
        verified: VerifiedRunnerCommand,
        sign: Callable[[], Awaitable[Any]],
        attempts: int,
        reject_if_applied: bool,
    ) -> None:
        instance_id = verified.command.deployment_instance_id
        existing = self._pending_stops.get(instance_id)
        if existing is not None and not existing.done():
            existing.cancel()
        task = asyncio.create_task(
            self._stop_pending_refusal(
                verified=verified,
                sign=sign,
                attempts=attempts,
                reject_if_applied=reject_if_applied,
            ),
            name=f"runner-refusal-pending-stop:{instance_id}:{verified.command.generation}",
        )
        self._pending_stops[instance_id] = task
        task.add_done_callback(
            lambda done, instance=instance_id: self._forget_pending_stop(instance, done)
        )

    def _forget_pending_stop(self, instance_id: object, task: asyncio.Task[None]) -> None:
        if self._pending_stops.get(instance_id) is task:
            del self._pending_stops[instance_id]

    async def _stop_pending_refusal(
        self,
        *,
        verified: VerifiedRunnerCommand,
        sign: Callable[[], Awaitable[Any]],
        attempts: int,
        reject_if_applied: bool,
    ) -> None:
        """Keep stopping the instance's node with back-off, then sign the kept refusal.

        Each attempt holds the instance as a command does; the back-off is waited
        without it, so a newer command can take the instance over meanwhile. Nothing
        raised here reaches the runner's supervision: one stuck instance must not
        end the others.
        """

        instance_id = verified.command.deployment_instance_id
        while True:
            await self._sleep(self._policy.backoff_for(attempts))
            async with self._lifecycle_lock(instance_id):
                try:
                    settled = await self._retry_pending_refusal(
                        verified, sign, attempts + 1, reject_if_applied
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as error:  # noqa: BLE001 - one instance must not end the runner
                    _slog.error(
                        "refusal_pending_stop_attempt_failed",
                        deployment_instance_id=str(instance_id),
                        generation=verified.command.generation,
                        error_type=type(error).__name__,
                    )
                    settled = False
            if settled:
                return
            attempts += 1

    async def _retry_pending_refusal(
        self,
        verified: VerifiedRunnerCommand,
        sign: Callable[[], Awaitable[Any]],
        attempts: int,
        reject_if_applied: bool,
    ) -> bool:
        """One attempt of a background stop; True once nothing is left for it to do."""

        instance_id = verified.command.deployment_instance_id
        pending = await self._durability.load_refusal_pending_stop(instance_id)
        if pending is None or not _same_command(pending.verified, verified):
            return True
        fields = {
            "deployment_instance_id": str(instance_id),
            "generation": verified.command.generation,
            "outcome": pending.outcome,
            "attempts": attempts,
        }
        try:
            await self._durability.check_terminal_outcome_committable(
                verified=verified,
                outcome=pending.outcome,
                reject_if_applied=reject_if_applied,
            )
        except RunnerStateSupersededError:
            return await self._drop_superseded_pending(pending)
        earlier = await self._suspend_engine_supervision(instance_id)
        failure = await self._stop_node_for_refusal(verified, None)
        if failure is not None:
            self._resume_supervision(earlier)
            _slog.error("replaced_generation_stop_stuck", **fields, error_type=failure)
            await self._note_pending_attempt(pending, stage="stop", attempts=attempts)
            return False
        try:
            await sign()
        except RunnerStateSupersededError:
            return await self._drop_superseded_pending(pending)
        except Exception as error:  # noqa: BLE001 - retried with back-off
            _slog.error("refusal_signing_stuck", **fields, error_type=type(error).__name__)
            await self._note_pending_attempt(pending, stage="sign", attempts=attempts)
            return False
        _slog.warning("refusal_pending_stop_settled", **fields)
        return True

    async def _note_pending_attempt(
        self, pending: RefusalPendingStop, *, stage: str, attempts: int
    ) -> None:
        await self._durability.record_refusal_pending_stop(
            delivery_id=pending.delivery_id,
            verified=pending.verified,
            outcome=pending.outcome,
            reason_code=pending.reason_code,
            stage=stage,
            attempts=attempts,
            running_generation=pending.running_generation,
            running_command_fingerprint=pending.running_command_fingerprint,
        )

    async def _drop_superseded_pending(self, pending: RefusalPendingStop) -> bool:
        # A newer command was recorded for the instance meanwhile; it owns the
        # instance, and the refusal it replaced is left unsigned.
        await self._durability.delete_refusal_pending_stop(pending.verified)
        _slog.warning(
            "refusal_pending_stop_superseded",
            deployment_instance_id=str(pending.verified.command.deployment_instance_id),
            refused_generation=pending.verified.command.generation,
            refused_command_fingerprint=pending.verified.command_fingerprint,
        )
        return True

    async def _hand_pending_stop_over(
        self, pending: RefusalPendingStop, newer: VerifiedRunnerCommand
    ) -> None:
        """A newer command for the instance takes over from a kept refusal.

        The background stop ends (it is waiting, since this command holds the
        instance), the record goes, and the refused command is left unsigned: the
        newer command's own path decides what happens to the instance, and signs
        stopped, if it does, only once no node runs.
        """

        instance_id = newer.command.deployment_instance_id
        # The record goes first: if it cannot, the kept refusal and its background
        # stop stay as they were and the newer command is retried.
        await self._durability.delete_refusal_pending_stop(pending.verified)
        task = self._pending_stops.pop(instance_id, None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        _slog.warning(
            "refusal_pending_stop_handed_over",
            deployment_instance_id=str(instance_id),
            refused_generation=pending.verified.command.generation,
            refused_command_fingerprint=pending.verified.command_fingerprint,
            generation=newer.command.generation,
            command_fingerprint=newer.command_fingerprint,
        )

    def pending_stop_in_progress(self, instance: object) -> bool:
        task = self._pending_stops.get(instance)
        return task is not None and not task.done()

    async def close_pending_stops(self) -> None:
        """Cancel every background stop; their records are settled at the next startup."""

        tasks = tuple(self._pending_stops.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _on_engine_supervision_done(
        self,
        instance_id: object,
        task: asyncio.Task[None],
    ) -> None:
        if self._engine_supervisions.get(instance_id) is task:
            self._engine_supervisions.pop(instance_id, None)
            # The supervised engine has ended or been given up: nothing is left to
            # put back under supervision.
            self._engine_supervision_contexts.pop(instance_id, None)
        if task.cancelled():
            return
        error = task.exception()
        if error is None:
            return
        if isinstance(error, EngineLifecycleQuarantined):
            logger.warning("runner engine supervision reached durable quarantine")
            return
        self._engine_supervision_failures.put_nowait(error)

    async def run_engine_supervision(self, stop: asyncio.Event) -> None:
        failure = asyncio.create_task(self._engine_supervision_failures.get())
        stopped = asyncio.create_task(stop.wait())
        try:
            done, _ = await asyncio.wait(
                {failure, stopped},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if failure in done:
                raise failure.result()
        finally:
            failure.cancel()
            stopped.cancel()
            await asyncio.gather(failure, stopped, return_exceptions=True)
            tasks = tuple(self._engine_supervisions.values())
            self._engine_supervisions.clear()
            self._engine_supervision_contexts.clear()
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    async def _with_heartbeat(self, delivery: InboundCommandDelivery, operation: Any) -> Any:
        stop = asyncio.Event()

        async def heartbeat() -> None:
            while True:
                try:
                    await asyncio.wait_for(
                        stop.wait(),
                        timeout=self._policy.in_progress_interval_seconds,
                    )
                    return
                except TimeoutError:
                    await delivery.in_progress()

        heartbeat_task = asyncio.create_task(heartbeat())
        try:
            return await operation
        finally:
            stop.set()
            if not heartbeat_task.done():
                heartbeat_task.cancel()
            done, pending = await asyncio.wait(
                {heartbeat_task},
                timeout=self._policy.in_progress_interval_seconds,
            )
            if heartbeat_task in done:
                try:
                    heartbeat_task.result()
                except asyncio.CancelledError:
                    pass
                except Exception as error:  # noqa: BLE001 - auxiliary lease failure is observed
                    logger.warning(
                        "runner command heartbeat ended after the main operation: %s",
                        type(error).__name__,
                    )
            elif pending:
                logger.warning("runner command heartbeat did not stop within its interval")
                heartbeat_task.add_done_callback(self._consume_heartbeat_result)

    @staticmethod
    def _consume_heartbeat_result(task: asyncio.Task) -> None:
        if task.cancelled():
            return
        try:
            task.exception()
        except asyncio.CancelledError:
            return

    async def _terminal_rejection(
        self,
        delivery: InboundCommandDelivery,
        intake: CommandIntakeResult,
        verified: VerifiedRunnerCommand,
        reason_code: str,
    ) -> RunnerCommandRuntimeResult:
        return await self._refuse_delivered(
            delivery, intake, verified, reason_code, outcome="retry_exhausted"
        )

    async def _refuse_delivered(
        self,
        delivery: InboundCommandDelivery,
        intake: CommandIntakeResult,
        verified: VerifiedRunnerCommand,
        reason_code: str,
        *,
        outcome: str,
    ) -> RunnerCommandRuntimeResult:
        delivery_id = delivery.delivery_id

        async def sign() -> None:
            await self._durability.commit_verified_terminal_outcome(
                delivery_id=delivery_id,
                verified=verified,
                outcome=outcome,
                reason_code=reason_code,
            )

        status = await self._settle_stopped_outcome(
            verified=verified,
            outcome=outcome,
            reason_code=reason_code,
            delivery_id=delivery_id,
            sign=sign,
            delivery=delivery,
        )
        return RunnerCommandRuntimeResult(
            status=status,
            intake=intake,
            reason_code={
                RunnerCommandRuntimeStatus.TERMINAL_REJECTED: reason_code,
                RunnerCommandRuntimeStatus.DEFERRED_AWAITING_REFUSAL_STOP: "refusal_stop_pending",
            }.get(status, "refusal_unsigned"),
        )

    async def _defer_awaiting_binding(
        self,
        delivery: InboundCommandDelivery,
        intake: CommandIntakeResult,
        verified: VerifiedRunnerCommand,
        binding_gap: str,
    ) -> RunnerCommandRuntimeResult:
        """Acknowledge a command this runner cannot yet sign for, and keep it.

        Intake has already recorded the command durably as the desired state, and
        nothing is activated or started for it. After a restart with a capability
        that binds it, startup recovery applies or refuses it and signs the
        outcome. A node of the instance that is already running keeps running
        until then, and a crash of it is not restarted (its supervision reads the
        newer command): that window ends only with the process, so it is reported
        as an error.
        """

        instance_id = verified.command.deployment_instance_id
        fields = {
            "delivery_id": delivery.delivery_id,
            "deployment_instance_id": str(instance_id),
            "generation": verified.command.generation,
            "lifecycle_state": str(verified.command.lifecycle_state),
            "binding_gap": binding_gap,
        }
        if self._instance_has_running_node(instance_id):
            _slog.error(
                "runner_command_deferred_while_node_runs",
                **fields,
                window_ends_at="process_restart",
            )
        else:
            _slog.warning("runner_command_awaiting_capability_binding", **fields)
        await delivery.ack()
        return RunnerCommandRuntimeResult(
            status=RunnerCommandRuntimeStatus.DEFERRED_AWAITING_BINDING,
            intake=intake,
            reason_code="awaiting_capability_binding",
        )

    async def _retry_or_exhaust(
        self,
        delivery: InboundCommandDelivery,
        intake: CommandIntakeResult,
        verified: VerifiedRunnerCommand,
        reason_code: str,
    ) -> RunnerCommandRuntimeResult:
        if delivery.delivered_count >= self._policy.max_deliver:
            return await self._terminal_rejection(
                delivery,
                intake,
                verified,
                f"retry_exhausted:{reason_code}",
            )
        await delivery.nak(delay=self._policy.backoff_for(delivery.delivered_count))
        return RunnerCommandRuntimeResult(
            status=RunnerCommandRuntimeStatus.RETRY_SCHEDULED,
            intake=intake,
            reason_code=reason_code,
        )


class _FailureKind(StrEnum):
    # Final for this command: committed and signed as retry_exhausted.
    REFUSED = "refused"
    # Already committed and signed by the lifecycle supervisor.
    QUARANTINED = "quarantined"
    # A dependency that may become available: retried.
    RETRYABLE = "retryable"
    # Not anticipated: retried within the delivery budget, and logged loudly.
    UNEXPECTED = "unexpected"


@dataclass(frozen=True, slots=True)
class _Failure:
    kind: _FailureKind
    reason_code: str


def _reason_code(prefix: str, error: BaseException) -> str:
    code = getattr(error, "code", None)
    value = getattr(code, "value", None)
    suffix = str(value or type(error).__name__).lower()
    return f"{prefix}:{suffix}"


def _classify_failure(error: Exception) -> _Failure:
    """The one classification of a failed start, for a command and a recovery alike.

    Only a defect of the artifact or a decision about the command is final; an
    environment that may change (a dependency, a node being released) is retried.
    """

    if isinstance(
        error,
        StrategyReleaseResolutionRejected
        | ArtifactVerificationError
        | DevelopmentSourceVerificationError,
    ):
        return _Failure(_FailureKind.REFUSED, _reason_code("artifact_authority_rejected", error))
    if isinstance(error, RunnerCredentialResolutionRejected | ArtifactRuntimeActivationError):
        return _Failure(_FailureKind.REFUSED, _reason_code("runtime_authority_rejected", error))
    if isinstance(error, EngineLifecycleRefused):
        # The lifecycle names the gate that refused and its closed code itself.
        return _Failure(_FailureKind.REFUSED, error.reason_code)
    if isinstance(error, RunnerEngineOccupied):
        return _Failure(_FailureKind.REFUSED, f"runtime_capacity_rejected:{error.reason_code}")
    if isinstance(error, RunnerEngineReleasing):
        return _Failure(_FailureKind.RETRYABLE, f"runtime_capacity_unavailable:{error.reason_code}")
    if isinstance(error, EngineLifecycleQuarantined):
        return _Failure(
            _FailureKind.QUARANTINED, _reason_code("engine_lifecycle_quarantined", error)
        )
    if isinstance(
        error,
        StrategyReleaseResolutionUnavailable
        | DevelopmentArtifactRuntimeBlocked
        | RunnerCredentialResolutionUnavailable
        | ArtifactRuntimeBlocked
        | EngineLifecycleBlocked,
    ):
        return _Failure(
            _FailureKind.RETRYABLE, _reason_code("runtime_dependency_unavailable", error)
        )
    return _Failure(_FailureKind.UNEXPECTED, _reason_code("runtime_apply_failed", error))


# Failures retried while attempts remain: a dependency that may become
# available, and anything not anticipated.
_MAY_PASS = frozenset({_FailureKind.RETRYABLE, _FailureKind.UNEXPECTED})


def _failure_detail(error: BaseException, failure: _Failure) -> dict[str, Any]:
    """What a log line needs to tell which dependency failed and how.

    The message is logged only for the dependency errors this runner raises
    itself, whose messages are fixed text with no credential or payload in
    them; the chain of causes is logged by type only, since a third-party
    message may carry a URL, a header or a response body.
    """

    causes: list[str] = []
    cause = error.__cause__ or error.__context__
    while cause is not None and len(causes) < 5:
        causes.append(type(cause).__name__)
        cause = cause.__cause__ or cause.__context__
    detail: dict[str, Any] = {"error_type": type(error).__name__, "error_cause_types": causes}
    if failure.kind is _FailureKind.RETRYABLE:
        detail["error_message"] = str(error)[:200]
    return detail


class _NoCapacity:
    """The engine does not report which instance holds its node."""


NO_CAPACITY = _NoCapacity()


def _same_command(left: VerifiedRunnerCommand, right: VerifiedRunnerCommand) -> bool:
    return (
        left.command.deployment_instance_id == right.command.deployment_instance_id
        and left.command.generation == right.command.generation
        and left.command_fingerprint == right.command_fingerprint
    )


def _recovery_delivery_id(verified: VerifiedRunnerCommand) -> str:
    return (
        f"startup-recovery:{verified.command.deployment_instance_id}:{verified.command.generation}"
    )


__all__ = [
    "RunnerEngineCapacityError",
    "RunnerEngineOccupied",
    "RunnerEngineReleasing",
    "RunnerCommandRuntimeCoordinator",
    "RunnerCommandRuntimeResult",
    "RunnerCommandRuntimeStatus",
    "RunnerCredentialResolutionError",
    "RunnerCredentialResolutionRejected",
    "RunnerCredentialResolutionUnavailable",
    "RunnerCredentialResolverV1",
]
