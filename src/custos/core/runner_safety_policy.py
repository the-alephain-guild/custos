"""Resolve durable verified runner policy into local execution guard limits."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from custos.contracts.crucible_runner_safety_policy import RunnerAggregateCapPolicyV1
from custos.core.fallback_breaker import FallbackBreakerConfig
from custos.core.local_cap import (
    LocalCapConfig,
    RunnerSafetyPolicyUnavailableError,
)
from custos.core.log import get_logger
from custos.core.runner_fact import (
    RunnerPolicyCommitResult,
    RunnerPolicyIdentityDecision,
    RunnerStateAuthorityError,
    RunnerStateStore,
)

_log = get_logger("custos.runner_safety_policy")


def _utc_now_datetime() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class RunnerSafetyLimits:
    local_cap: LocalCapConfig
    breaker: FallbackBreakerConfig
    policy_id: UUID | None
    policy_digest: str | None
    owner_policy: bool
    source: str

    @classmethod
    def from_verified_policy(cls, policy: RunnerAggregateCapPolicyV1) -> RunnerSafetyLimits:
        cap = LocalCapConfig.from_verified_policy(policy)
        breaker = FallbackBreakerConfig.from_verified_policy(policy)
        return cls(
            local_cap=cap,
            breaker=breaker,
            policy_id=policy.policy_id,
            policy_digest=policy.policy_digest,
            owner_policy=True,
            source="verified_crucible_runner_policy",
        )

    @classmethod
    def strictest_local_fallback(cls, trading_mode: str) -> RunnerSafetyLimits:
        return cls(
            local_cap=LocalCapConfig.strictest_local_fallback(trading_mode),
            breaker=FallbackBreakerConfig.strictest_local_fallback(trading_mode),
            policy_id=None,
            policy_digest=None,
            owner_policy=False,
            source="strictest_non_live_local_fallback",
        )


class RunnerSafetyPolicyResolver(Protocol):
    async def resolve(self, trading_mode: str) -> RunnerSafetyLimits: ...


@dataclass(frozen=True, slots=True)
class DurableRunnerSafetyPolicyResolver:
    """Resolve only a current owner-signed policy from RunnerFact SQLite state."""

    store: RunnerStateStore
    now: Callable[[], datetime] = _utc_now_datetime

    async def resolve(self, trading_mode: str) -> RunnerSafetyLimits:
        try:
            durable = await self.store.load_effective_runner_safety_policy(
                trading_mode,
                now=self.now(),
            )
        except RunnerStateAuthorityError as exc:
            raise RunnerSafetyPolicyUnavailableError(
                "verified runner safety policy is unavailable"
            ) from exc
        return RunnerSafetyLimits.from_verified_policy(durable.policy)


async def resolve_runner_safety_limits(
    resolver: RunnerSafetyPolicyResolver | None,
    trading_mode: str,
) -> RunnerSafetyLimits:
    if resolver is None:
        return RunnerSafetyLimits.strictest_local_fallback(trading_mode)
    return await resolver.resolve(trading_mode)


def log_runner_policy_decision(
    policy: RunnerAggregateCapPolicyV1, result: RunnerPolicyCommitResult
) -> None:
    """Say what became of a policy, unless it simply followed the recorded one."""

    fields = {
        "trading_mode": policy.trading_mode,
        "policy_id": str(policy.policy_id),
        "revision": policy.revision,
        "recorded_revision": result.recorded_revision,
    }
    if result.decision is RunnerPolicyIdentityDecision.CONFLICT:
        _log.error(
            "runner_safety_policy_conflict",
            reason_code=result.reason_code,
            effect="orders that add risk stop until a later revision is recorded",
            **fields,
        )
    elif result.decision is RunnerPolicyIdentityDecision.SUPERSEDED:
        _log.info("runner_safety_policy_superseded", **fields)
    elif policy.revision > (result.recorded_revision or 0) + 1:
        _log.warning("runner_safety_policy_revisions_missed", **fields)


__all__ = [
    "DurableRunnerSafetyPolicyResolver",
    "RunnerSafetyLimits",
    "RunnerSafetyPolicyResolver",
    "RunnerSafetyPolicyUnavailableError",
    "log_runner_policy_decision",
    "resolve_runner_safety_limits",
]
