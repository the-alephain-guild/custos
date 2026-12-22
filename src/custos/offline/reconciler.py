"""Reconcile offline desired state and report what was actually observed.

The engine host reads canonical runtime keys the offline spec does not carry, so
one translation happens here and only here: identity is derived deterministically
from the spec id, and the digest from the spec's own content. Deriving rather
than inventing means a restarted runner recognises the instance it was already
running.

Nothing here is authoritative. The status this publishes is what the operator's
own harness waits on, not a business fact, and it is never promotion evidence.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final, Protocol
from uuid import UUID, uuid5

import uuid6

from custos.contracts import LifecycleState
from custos.core.fallback_breaker import FallbackBreakerConfig
from custos.core.log import get_logger
from custos.offline.execution_history import OfflineExecutionHistory
from custos.offline.mode_guard import refuse_live
from custos.offline.safety import OfflineExposureGuard, resolve_breaker_config
from custos.offline.spec import (
    OfflineDeploymentMessage,
    OfflineDeploymentSpec,
    now_rfc3339_nanos,
    offline_subject,
)
from custos.offline.state import AppliedRecord
from custos.offline.strategy_config import StrategyTradingConfig

_log = get_logger("custos.offline.reconciler")

_IDENTITY_NAMESPACE: Final = UUID("6f9619ff-8b86-d011-b42d-00c04fc964ff")
_NON_RUNNING_STATES: Final = frozenset(
    {LifecycleState.PAUSED, LifecycleState.STOPPED, LifecycleState.ARCHIVED}
)
_POLL_SECS: Final = 0.5
_RETRY_SECS: Final = 5.0

PublishStatus = Callable[[str, bytes], Awaitable[None]]


class Settlement(StrEnum):
    """How a delivery was disposed of.

    The safety rule draws this line: invalid commands are terminally rejected and
    audited, while transient engine or delivery failures stay retryable. A message
    that cannot be parsed will not parse on redelivery either, so asking for it
    again turns one bad message into an endless one.
    """

    APPLIED = "applied"
    REJECTED = "rejected"
    RETRYABLE = "retryable"


class OfflineEngine(Protocol):
    """The slice of the engine host contract this lane needs."""

    async def deploy(self, spec: dict, credential: dict, artifact: Any) -> str: ...

    async def reconfigure(self, spec: dict) -> None: ...

    async def stop(self, deployment_instance_id: str) -> None: ...

    def attached(self, deployment_instance_id: str) -> bool:
        """Whether this engine is holding that instance right now.

        Attachment does not outlive the process that made it, so this is the only
        thing that can tell a running deployment apart from one a previous process
        left a record of.
        """

    def supports_trading_mode(self, mode: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class OfflineRuntimeIdentity:
    deployment_instance_id: UUID
    deployment_spec_id: UUID
    deployment_spec_digest: str


def runtime_identity(
    spec: OfflineDeploymentSpec, trading: StrategyTradingConfig | None
) -> OfflineRuntimeIdentity:
    """Derive the runtime keys from the spec, so they survive a restart."""

    return OfflineRuntimeIdentity(
        deployment_instance_id=uuid5(_IDENTITY_NAMESPACE, f"instance:{spec.spec_id}"),
        deployment_spec_id=uuid5(_IDENTITY_NAMESPACE, f"spec:{spec.spec_id}"),
        deployment_spec_digest=_content_digest(spec, trading),
    )


def runtime_spec(
    spec: OfflineDeploymentSpec,
    identity: OfflineRuntimeIdentity,
    trading: StrategyTradingConfig,
) -> dict[str, Any]:
    """Present the offline spec in the shape the engine host reads.

    Connector, pairs and leverage come from the strategy's config, the same
    values the strategy itself reads, so the host and the strategy agree.
    """

    document = spec.model_dump(mode="json")
    document.update(
        {
            "connector": trading.connector,
            "pairs": list(trading.pairs),
            "leverage": trading.leverage,
            "deployment_instance_id": str(identity.deployment_instance_id),
            "deployment_spec_id": str(identity.deployment_spec_id),
            "deployment_spec_digest": identity.deployment_spec_digest,
            # Outside sandbox the host partitions live venue accounts by credential
            # scope, so that two deployments cannot trade one exchange account into
            # each other's positions. A signed command carries that scope; an
            # offline spec carries the credential itself, and the partition asks
            # exactly which credential this is. Deriving it here keeps the host's
            # refusal intact on this lane instead of leaving it unreachable — which
            # is what it was, because the spec schema forbids unknown keys and has
            # no scope field to fill in.
            "credential_scope": {
                "scope_id": str(
                    uuid5(
                        _IDENTITY_NAMESPACE,
                        f"credential:{spec.provenance_ref.credential_id}",
                    )
                ),
            },
        }
    )
    return document


class AppliedStore(Protocol):
    """Where applied generations survive a restart."""

    def load(self) -> dict[str, AppliedRecord]: ...

    def save(self, spec_id: str, record: AppliedRecord) -> None: ...


@dataclass
class _Applied:
    """What is remembered about a spec id, and how far each half of it travels.

    ``generation`` is meant to survive a restart; recording it is the reason the
    store exists. ``container_id`` is what the engine handed back when it took the
    deployment, so it describes an attachment — and an attachment does not outlive
    the process that made it. It is kept as provenance and never decides what to
    ask the engine to do; that question goes to ``OfflineEngine.attached``.
    """

    generation: int = 0
    container_id: str = ""


class OfflineReconciler:
    """Apply each generation once and report the generation actually reached."""

    def __init__(
        self,
        *,
        tenant_id: str,
        runner_label: str,
        strategy_id: str,
        engine: OfflineEngine,
        publish: PublishStatus,
        artifact_for: Callable[[OfflineDeploymentSpec], Any],
        credential_for: Callable[[OfflineDeploymentSpec], dict],
        strategy_config_for: Callable[[OfflineDeploymentSpec], StrategyTradingConfig],
        applied_store: AppliedStore | None = None,
        guard: OfflineExposureGuard | None = None,
        history: OfflineExecutionHistory | None = None,
    ) -> None:
        self._tenant_id = tenant_id
        self._runner_label = runner_label
        self._strategy_id = strategy_id
        self._engine = engine
        self._publish = publish
        self._artifact_for = artifact_for
        self._credential_for = credential_for
        self._strategy_config_for = strategy_config_for
        self._store = applied_store
        self._guard = guard
        self._history = history
        self._applied: dict[str, _Applied] = {
            spec_id: _Applied(generation=record.generation, container_id=record.container_id)
            for spec_id, record in (applied_store.load() if applied_store else {}).items()
        }
        # What this process has running, by spec id: the spec it runs and the
        # instance holding it. Shutdown stops exactly these.
        self._running: dict[str, tuple[OfflineDeploymentSpec, str]] = {}

    async def run(self, subscription: Any, stop: asyncio.Event) -> None:
        """Consume desired state until asked to stop, outliving bad messages."""

        while not stop.is_set():
            try:
                message = await subscription.next_msg(timeout=_POLL_SECS)
            except TimeoutError:
                continue
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a broken read must not end the loop
                _log.warning("offline_desired_state_read_failed", error=str(exc))
                await asyncio.sleep(_POLL_SECS)
                continue
            settlement = await self.handle(message.data)
            try:
                await self._settle(message, settlement)
            except Exception as exc:  # a failed acknowledgement must not stop the local guard
                _log.warning(
                    "offline_delivery_settlement_failed",
                    settlement=settlement.value,
                    error_type=type(exc).__name__,
                )

    async def handle(self, data: bytes) -> Settlement:
        """Apply the desired state in ``data`` and say how it was disposed of."""

        try:
            message = OfflineDeploymentMessage.parse(data, expected_tenant_id=self._tenant_id)
        except Exception as exc:  # noqa: BLE001 - unreadable is terminal, not fatal to the loop
            _log.error("offline_desired_state_rejected", error=str(exc))
            return Settlement.REJECTED
        return await self.apply(message.spec)

    async def _settle(self, message: Any, settlement: Settlement) -> None:
        """Acknowledge what is finished; ask again only for what could succeed later."""

        if settlement is Settlement.RETRYABLE:
            negative = getattr(message, "nak", None)
            if negative is not None:
                await negative(delay=_RETRY_SECS)
                return
            _log.warning("offline_delivery_not_settled", settlement=settlement.value)
            return
        acknowledge = getattr(message, "ack", None)
        if acknowledge is not None:
            await acknowledge()
            return
        _log.warning("offline_delivery_not_settled", settlement=settlement.value)

    async def apply(self, spec: OfflineDeploymentSpec) -> Settlement:
        refuse_live(spec.trading_mode.value, source="deployment spec")
        if self._guard is not None and not self._guard.allows_new_generations():
            # Terminal: redelivering this generation will not unfreeze the breaker,
            # and admitting it would hand back the exposure the guard just flattened.
            _log.error(
                "offline_generation_refused_after_trip",
                spec_id=spec.spec_id,
                generation=spec.generation,
            )
            await self._report(spec, healthy=False)
            return Settlement.REJECTED

        try:
            limits = resolve_breaker_config(spec)
        except ValueError as exc:
            # Terminal: the same spec will not read any better on redelivery, and
            # starting it under ceilings nobody could read is the worse answer.
            _log.error(
                "offline_exposure_limits_rejected",
                spec_id=spec.spec_id,
                generation=spec.generation,
                error=str(exc),
            )
            await self._report(spec, healthy=False)
            return Settlement.REJECTED

        applied = self._applied.setdefault(spec.spec_id, _Applied())
        trading: StrategyTradingConfig | None = None
        if spec.lifecycle_state not in _NON_RUNNING_STATES:
            # Only a running deployment needs trading parameters; a stop must
            # stay possible when the strategy config it no longer uses is bad.
            try:
                trading = self._strategy_config_for(spec)
            except ValueError as exc:
                # Terminal: the same config will not read better on redelivery.
                _log.error(
                    "offline_strategy_config_rejected",
                    spec_id=spec.spec_id,
                    generation=spec.generation,
                    error=str(exc),
                )
                await self._report(spec, healthy=False)
                return Settlement.REJECTED
        identity = runtime_identity(spec, trading)

        if spec.generation < applied.generation:
            _log.warning(
                "offline_desired_state_stale",
                spec_id=spec.spec_id,
                generation=spec.generation,
                applied_generation=applied.generation,
            )
            return Settlement.APPLIED
        if spec.generation == applied.generation:
            if self._engine_is_where_the_spec_asks(spec, identity):
                await self._report(spec, healthy=True)
                return Settlement.APPLIED
            # The record says this generation was applied, and it was — by a
            # process that is gone. Reporting healthy here is worse than failing:
            # the consumer's wait-status passes over an engine running nothing.
            _log.info(
                "offline_applied_generation_not_in_place",
                spec_id=spec.spec_id,
                generation=spec.generation,
                lifecycle_state=spec.lifecycle_state.value,
            )

        if not self._engine.supports_trading_mode(spec.trading_mode.value):
            # Terminal: this engine will not grow the capability on redelivery.
            _log.error(
                "offline_engine_cannot_run_mode",
                spec_id=spec.spec_id,
                mode=spec.trading_mode.value,
            )
            await self._report(spec, healthy=False)
            return Settlement.REJECTED

        try:
            transition = (
                self._guard.lifecycle_transition() if self._guard else contextlib.nullcontext()
            )
            async with transition:
                applied.container_id = await self._engage(spec, applied, identity, trading)
        except Exception as exc:  # noqa: BLE001 - a failed apply is reported, then retried
            _log.error(
                "offline_reconcile_failed",
                spec_id=spec.spec_id,
                generation=spec.generation,
                error=str(exc),
            )
            await self._report(spec, healthy=False)
            return Settlement.RETRYABLE

        applied.generation = spec.generation
        self._remember(spec.spec_id, applied)
        if spec.lifecycle_state in _NON_RUNNING_STATES:
            self._running.pop(spec.spec_id, None)
        else:
            self._running[spec.spec_id] = (spec, str(identity.deployment_instance_id))
        self._update_guard(spec, identity, limits)
        await self._report(spec, healthy=True)
        return Settlement.APPLIED

    def _engine_is_where_the_spec_asks(
        self,
        spec: OfflineDeploymentSpec,
        identity: OfflineRuntimeIdentity,
    ) -> bool:
        """Whether an already-applied generation needs nothing done to it.

        A running spec asks for an attached engine; a stopped one asks for the
        absence of it. Either way the question goes to the engine, because the
        applied record survives a restart and the attachment it describes does not.
        """

        wants_an_engine = spec.lifecycle_state not in _NON_RUNNING_STATES
        attached = self._engine.attached(str(identity.deployment_instance_id))
        return bool(attached) == wants_an_engine

    def _update_guard(
        self,
        spec: OfflineDeploymentSpec,
        identity: OfflineRuntimeIdentity,
        limits: FallbackBreakerConfig,
    ) -> None:
        """Tell the guard what changed, once the engine is in the asked-for state.

        There is no await between the engine reaching that state and this call, so
        the tick cannot observe a running deployment nobody is watching.
        """

        if self._guard is None:
            return
        if spec.lifecycle_state in _NON_RUNNING_STATES:
            self._guard.release(spec.spec_id)
            return
        self._guard.watch(spec.spec_id, str(identity.deployment_instance_id), limits)

    def _remember(self, spec_id: str, applied: _Applied) -> None:
        if self._store is None:
            return
        try:
            self._store.save(
                spec_id,
                AppliedRecord(generation=applied.generation, container_id=applied.container_id),
            )
        except Exception as exc:  # noqa: BLE001 - forgetting is worse than not recording
            _log.warning("offline_applied_state_not_recorded", spec_id=spec_id, error=str(exc))

    async def _engage(
        self,
        spec: OfflineDeploymentSpec,
        applied: _Applied,
        identity: OfflineRuntimeIdentity,
        trading: StrategyTradingConfig | None,
    ) -> str:
        deployment_instance_id = str(identity.deployment_instance_id)
        if spec.lifecycle_state in _NON_RUNNING_STATES:
            try:
                await self._engine.stop(deployment_instance_id)
            finally:
                unfinished = self._stop_unfinished(deployment_instance_id)
                if unfinished and self._guard is not None:
                    # No run is left whose exposure could be read.
                    self._guard.release(spec.spec_id)
            if self._engine.attached(deployment_instance_id):
                raise RuntimeError("offline runtime did not reach the requested non-running state")
            if unfinished == "flatten_unfinished":
                raise RuntimeError(
                    "an earlier stop lost its node before the position was closed: it may be "
                    "open at the venue without a stop until the deployment runs again"
                )
            if unfinished:
                raise RuntimeError(
                    "an earlier stop lost its node before the positions were covered by stops: "
                    "they may be open at the venue without a stop until the deployment runs again"
                )
            return ""
        if trading is None:
            raise RuntimeError("a running offline deployment reached the engine without its config")
        document = runtime_spec(spec, identity, trading)
        credential = self._credential_for(spec)
        artifact = self._artifact_for(spec)
        if self._engine.attached(deployment_instance_id):
            await self._engine.stop(deployment_instance_id)
            if self._engine.attached(deployment_instance_id):
                raise RuntimeError("previous offline runtime did not stop")
            if self._guard is not None:
                self._guard.runtime_stopped(spec.spec_id)
        if self._history is not None:
            self._history.bind(
                deployment_instance_id, identity.deployment_spec_digest, spec, trading
            )
        return await self._engine.deploy(document, credential, artifact)

    async def shutdown(self, *, deadline: float) -> bool:
        """Stop every deployment this process runs, and say whether each one stopped.

        Stopping through the engine is what lets a strategy clean up: its own stop
        handler cancels what it had resting, and the host's shutdown policy runs
        before the node goes down. Leaving the deployments to die with the process
        skips all of it and leaves orders on the exchange nobody asked to keep.

        One deadline covers all of them, so the whole shutdown fits inside the
        grace period the process is given before it is killed. A stop the guard
        already has under way is waited on rather than started again. How each
        deployment ended goes into one summary event and into its last status, so
        a stop that did not finish says what it left behind.
        """

        loop = asyncio.get_running_loop()
        ends_at = loop.time() + deadline
        all_stopped = True
        summary: list[dict[str, Any]] = []
        for spec_id, (spec, deployment_instance_id) in tuple(self._running.items()):
            outcome = "stopped"
            in_progress = self._guard.stop_in_progress(spec_id) if self._guard else None
            stopping = (
                asyncio.shield(in_progress)
                if in_progress is not None
                else self._engine.stop(deployment_instance_id)
            )
            try:
                await asyncio.wait_for(stopping, timeout=max(ends_at - loop.time(), 0.0))
            except TimeoutError:
                outcome = "stop_timed_out"
                _log.error(
                    "offline_shutdown_stop_unconfirmed",
                    spec_id=spec_id,
                    deployment_instance_id=deployment_instance_id,
                    deadline_seconds=deadline,
                )
            except Exception as exc:  # noqa: BLE001 - one failed stop must not skip the rest
                outcome = "stop_failed"
                _log.error(
                    "offline_shutdown_stop_failed",
                    spec_id=spec_id,
                    deployment_instance_id=deployment_instance_id,
                    error=str(exc),
                )
            unfinished = self._stop_unfinished(deployment_instance_id)
            # A stop that raised is not made a success by its node being gone: the node may
            # have gone with what the stop was there to settle.
            stopped = (
                outcome == "stopped"
                and not self._engine.attached(deployment_instance_id)
                and not unfinished
            )
            if unfinished:
                outcome = unfinished
            elif outcome == "stopped" and not stopped:
                outcome = "still_held"
            all_stopped = all_stopped and stopped
            stop_summary = {
                "outcome": outcome,
                "residual_orders": self._stop_residue(deployment_instance_id),
                "dust": self._stop_dust(deployment_instance_id),
            }
            summary.append(
                {
                    "spec_id": spec_id,
                    "deployment_instance_id": deployment_instance_id,
                    **stop_summary,
                }
            )
            if stopped:
                self._running.pop(spec_id, None)
                if self._guard is not None:
                    self._guard.release(spec_id)
                _log.info("offline_shutdown_deployment_stopped", spec_id=spec_id)
            await self._report(
                spec, healthy=stopped, phase=LifecycleState.STOPPED, stop_summary=stop_summary
            )
        if summary:
            (_log.info if all_stopped else _log.error)(
                "offline_shutdown_summary", clean=all_stopped, deployments=summary
            )
        return all_stopped

    def _stop_unfinished(self, deployment_instance_id: str) -> str | None:
        """What a stop left unsettled when the node went: ``flatten_unfinished`` where the
        flatten it had declared was not confirmed, ``position_unprotected`` where it kept
        the positions and never saw them covered by stops. None while the node is there,
        or where neither happened. Another stop finds nothing running then, and settles
        nothing."""

        if self._engine.attached(deployment_instance_id):
            return None
        for probe_name, outcome in (
            ("flatten_unfinished", "flatten_unfinished"),
            ("preserve_unprotected", "position_unprotected"),
        ):
            probe = getattr(self._engine, probe_name, None)
            if callable(probe) and bool(probe(deployment_instance_id)):
                return outcome
        return None

    def _stop_residue(self, deployment_instance_id: str) -> dict[str, int] | None:
        """What the engine says is still open after the stop, by why; None if it cannot say."""

        probe = getattr(self._engine, "stop_residue", None)
        if not callable(probe):
            return None
        try:
            return probe(deployment_instance_id)
        except Exception as exc:  # noqa: BLE001 - the summary must still be written
            _log.warning(
                "offline_shutdown_residue_unreadable",
                deployment_instance_id=deployment_instance_id,
                error=str(exc),
            )
            return None

    def _stop_dust(self, deployment_instance_id: str) -> list[dict[str, Any]] | None:
        """The holdings below what the venue trades, left after the stop; None if unknown.

        Dust is not residue: no order could have taken it, so a clean stop still
        leaves it, and saying so is what tells the operator it is not a failure.
        """

        probe = getattr(self._engine, "stop_dust", None)
        if not callable(probe):
            return None
        try:
            return probe(deployment_instance_id)
        except Exception as exc:  # noqa: BLE001 - the summary must still be written
            _log.warning(
                "offline_shutdown_dust_unreadable",
                deployment_instance_id=deployment_instance_id,
                error=str(exc),
            )
            return None

    async def _report(
        self,
        spec: OfflineDeploymentSpec,
        *,
        healthy: bool,
        phase: LifecycleState | None = None,
        stop_summary: dict[str, Any] | None = None,
    ) -> None:
        """Publish observed state, and keep running if the channel is gone.

        Losing the status channel says nothing about whether the strategy should
        still be trading, so a failure here is logged and left at that.
        """

        payload = {
            "observed_generation": spec.generation,
            "phase": (phase or spec.lifecycle_state).value,
            "health": "healthy" if healthy else "unhealthy",
        }
        if stop_summary is not None:
            payload["stop_summary"] = stop_summary
        envelope = {
            "envelope_version": 1,
            "event_id": str(uuid6.uuid7()),
            "tenant_id": self._tenant_id,
            "occurred_at": now_rfc3339_nanos(),
            "payload_schema_version": 1,
            "payload": payload,
        }
        subject = offline_subject(
            self._tenant_id, "deployment_status", self._runner_label, spec.spec_id
        )
        try:
            await self._publish(subject, json.dumps(envelope, separators=(",", ":")).encode())
        except Exception as exc:  # noqa: BLE001 - reporting is not a condition of trading
            _log.warning(
                "offline_status_publish_failed",
                subject=subject,
                generation=spec.generation,
                error=str(exc),
            )


def _content_digest(spec: OfflineDeploymentSpec, trading: StrategyTradingConfig | None) -> str:
    content = {
        "spec": spec.model_dump(mode="json"),
        "strategy_config": trading.digest if trading is not None else None,
    }
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
