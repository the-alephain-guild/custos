"""Tell the control plane which safety policy a runner works under, and what became of each.

The report is a runtime log fact of every deployment that is running in the policy's mode:
those facts belong to a deployment, so a mode with none running says nothing until one
starts. Every report names the policy in use, so the latest one is enough to compare with
the policy last published.
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Literal, Protocol
from uuid import UUID, uuid4

from custos.contracts.crucible_runner_safety_policy import RunnerAggregateCapPolicyV1
from custos.core.log import get_logger
from custos.core.runner_fact import (
    DurableRunnerSafetyPolicy,
    RunnerFactAuthority,
    RunnerStateAuthorityError,
    runner_fact_event_id,
)

_log = get_logger("custos.runner_safety_policy")

COMPONENT = "custos.safety_policy"
MESSAGE = "runner_safety_policy_reported"

PolicyOutcome = Literal["in_use", "accepted", "accepted_with_gap", "superseded", "refused"]
_LEVELS: dict[str, str] = {"accepted_with_gap": "WARN", "refused": "ERROR"}
# Messages remembered as reported. The outbox keeps a repeat out for good; this only saves
# asking it for each redelivery.
_REMEMBERED = 1024


class _RunningDeployment(Protocol):
    @property
    def authority(self) -> RunnerFactAuthority: ...


class _RuntimeLogs(Protocol):
    async def emit(self, authority: RunnerFactAuthority, **event: Any) -> object: ...


class _RecordedPolicies(Protocol):
    async def load_recorded_runner_safety_policy(
        self, trading_mode: str
    ) -> DurableRunnerSafetyPolicy: ...


def _named(prefix: str, policy: RunnerAggregateCapPolicyV1 | None) -> dict[str, Any]:
    return {
        f"{prefix}policy_id": str(policy.policy_id) if policy else None,
        f"{prefix}revision": policy.revision if policy else None,
        f"{prefix}policy_digest": policy.policy_digest if policy else None,
        f"{prefix}{'status' if prefix else 'policy_status'}": policy.status if policy else None,
    }


class RunnerSafetyPolicyReporter:
    """A report that fails is logged and dropped: it never holds up a policy or a stop."""

    def __init__(
        self,
        *,
        deployments: Callable[[], Iterable[_RunningDeployment]],
        logs: _RuntimeLogs,
        policies: _RecordedPolicies,
    ) -> None:
        self._deployments = deployments
        self._logs = logs
        self._policies = policies
        self._process = uuid4()
        self._introduced: set[RunnerFactAuthority] = set()
        self._reported: OrderedDict[tuple[str, str, str], None] = OrderedDict()

    async def introduce(self) -> None:
        """Report the policy in use, once for each deployment this process has started."""

        running = {deployment.authority for deployment in self._deployments()}
        for authority in running - self._introduced:
            correlation = ("in_use", self._process, authority.generation)
            if await self._report(authority, "in_use", correlation=correlation):
                self._introduced.add(authority)

    async def received(
        self,
        trading_mode: str,
        envelope: bytes,
        outcome: PolicyOutcome,
        *,
        policy: RunnerAggregateCapPolicyV1 | None = None,
        reason_code: str | None = None,
    ) -> None:
        """Report what became of one message, once however often it is delivered.

        ``policy`` is left out for a message that did not verify: nothing in it is known
        to be true.
        """
        digest = hashlib.sha256(envelope).hexdigest()
        for deployment in tuple(self._deployments()):
            authority = deployment.authority
            key = (authority.stream_key, digest, outcome)
            if authority.trading_mode != trading_mode or key in self._reported:
                continue
            if await self._report(
                authority,
                outcome,
                correlation=("received", digest),
                policy=policy,
                reason_code=reason_code,
                envelope_digest=digest,
            ):
                self._reported[key] = None
                while len(self._reported) > _REMEMBERED:
                    self._reported.popitem(last=False)

    async def _report(
        self,
        authority: RunnerFactAuthority,
        outcome: PolicyOutcome,
        *,
        correlation: tuple[object, ...],
        policy: RunnerAggregateCapPolicyV1 | None = None,
        reason_code: str | None = None,
        envelope_digest: str | None = None,
    ) -> bool:
        try:
            await self._logs.emit(
                authority,
                level=_LEVELS.get(outcome, "INFO"),
                component=COMPONENT,
                message=MESSAGE,
                structured_fields=await self._fields(
                    authority.trading_mode, outcome, policy, reason_code, envelope_digest
                ),
                correlation_id=_correlation(authority, correlation),
            )
        except Exception as exc:  # noqa: BLE001 - a report must not hold up the runner
            _log.error(
                "runner_safety_policy_report_failed",
                deployment_instance_id=str(authority.deployment_instance_id),
                outcome=outcome,
                error_type=type(exc).__name__,
            )
            return False
        return True

    async def _fields(
        self,
        trading_mode: str,
        outcome: PolicyOutcome,
        policy: RunnerAggregateCapPolicyV1 | None,
        reason_code: str | None,
        envelope_digest: str | None,
    ) -> Mapping[str, Any]:
        try:
            in_use = (await self._policies.load_recorded_runner_safety_policy(trading_mode)).policy
        except RunnerStateAuthorityError:
            in_use = None
        return {
            "outcome": outcome,
            "reason_code": reason_code,
            "trading_mode": trading_mode,
            **_named("", policy),
            **_named("in_use_", in_use),
            "signed_envelope_digest": envelope_digest,
        }


def _correlation(authority: RunnerFactAuthority, parts: tuple[object, ...]) -> UUID:
    return runner_fact_event_id(authority.stream_key, MESSAGE, *(str(part) for part in parts))


__all__ = ["COMPONENT", "MESSAGE", "PolicyOutcome", "RunnerSafetyPolicyReporter"]
