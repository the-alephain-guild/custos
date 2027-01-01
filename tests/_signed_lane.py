"""The signed lane from the control consumer down to the engine, for tests of its transport.

The store, the intake, the coordinator, the lifecycle and the control consumer are the real
ones, and so are the signatures. The engine is played.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from custos.artifacts.runtime import ArtifactRuntimeCapabilityV1
from custos.core.engine_lifecycle import EngineLifecycleConfig, EngineLifecycleSupervisor
from custos.core.runner_command_intake import CommandDeliveryPolicy, CommandIntakeCoordinator
from custos.core.runner_command_runtime import RunnerCommandRuntimeCoordinator
from custos.core.runner_control_consumer import RunnerControlConsumerV1
from tests.test_runner_command_runtime import _ArtifactRuntime, _Resolver
from tests.test_runner_fact_store import (
    OTHER_COMMAND_SIGNING_KEY,
    _command_authenticator,
    _signed_command_fixture,
)
from tests.test_runner_policy_runtime import _policy_authenticator, _prior, _verified_policy
from tests.test_runner_refusal_pending_stop import _GenerationEngine
from tests.test_runner_replacement_failure_modes import _Credentials, _lifecycle_facts
from tests.test_terminal_valuation_at_stop import _store

TENANT = "acme"


async def until(condition: Callable[[], Any], timeout: float = 5.0) -> None:
    ends = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < ends, "it did not happen in time"
        await asyncio.sleep(0.005)


class PlayedDeliveries:
    """A subscription that brings what ``messages`` yields, and then ends the consumer."""

    def __init__(self, messages: AsyncIterator[Any], stop: asyncio.Event) -> None:
        self._messages, self._stop = messages, stop

    async def next_msg(self, timeout: float) -> Any:
        try:
            return await anext(self._messages)
        except StopAsyncIteration:
            self._stop.set()
            raise TimeoutError from None


class _Releases(_Resolver, _ArtifactRuntime):
    """A release for every command, activated in the store as the runner's own runtime does."""

    def __init__(self, store: Any) -> None:
        super().__init__()
        self._store = store

    async def resolve(self, verified: Any) -> SimpleNamespace:
        self._verified = verified
        return await super().resolve(verified)

    async def activate(self, prepared: Any, *, loader: Any) -> SimpleNamespace:
        activation_id = f"activation-{uuid4()}"
        await self._store.record_artifact_activation(
            verified=self._verified,
            activation_id=activation_id,
            artifact_identity_digest="c" * 64,
            artifact_authority_digest="d" * 64,
        )
        return SimpleNamespace(activation_id=activation_id, strategy=object())


class SignedLane:
    def __init__(
        self, directory: Path, *, after: SignedLane | None = None, **consumer_options: Any
    ) -> None:
        """``after`` is the lane of a process that is gone, whose state this one finds."""
        self.database = directory / "runner-state.sqlite3"
        # Its stops seal the stream of the instance, as those of a runner that values them do.
        self.outbox, self.store = _store(self.database)
        self.engine = _GenerationEngine()
        self._policy_key = after._policy_key if after else Ed25519PrivateKey.generate()
        self._policies: list[Any] = list(after._policies) if after else []
        releases = _Releases(self.store)
        policy = CommandDeliveryPolicy()
        self.runtime = RunnerCommandRuntimeCoordinator(
            intake=CommandIntakeCoordinator(
                authenticator=_command_authenticator(), durability=self.store, policy=policy
            ),
            durability=self.store,
            release_resolver=releases,
            artifact_runtime=releases,
            entry_point_loader=object(),
            credential_resolver=_Credentials({"api_key": "fake-key"}),
            engine_lifecycle=EngineLifecycleSupervisor(
                engine=self.engine,
                state_store=self.store,
                artifact_capability=ArtifactRuntimeCapabilityV1.production_ready(),
                config=EngineLifecycleConfig(),
            ),
            delivery_policy=policy,
            capability_binding=lambda _verified: None,
            node_capacity=self.engine,
        )
        self.control = RunnerControlConsumerV1(
            command_runtime=self.runtime,
            policy_authenticator=_policy_authenticator(self._policy_key),
            state_store=self.store,
            **consumer_options,
        )

    # ---- what the control plane signs

    def command(
        self, generation: int, lifecycle_state: str = "running", *, other_bytes: bool = False
    ) -> tuple[str, bytes]:
        def mutate(event: dict[str, Any]) -> None:
            event["payload"]["generation"] = event["aggregate_version"] = generation
            event["payload"]["lifecycle_state"] = lifecycle_state
            if other_bytes:
                event["occurred_at"] = "2026-07-15T00:00:01.000000000Z"

        data, subject = _signed_command_fixture(mutate_event=mutate)
        return subject, data

    def command_nobody_signed(self) -> tuple[str, bytes]:
        data, subject = _signed_command_fixture(private_key=OTHER_COMMAND_SIGNING_KEY)
        return subject, data

    def next_policy(self) -> tuple[str, bytes]:
        previous = self._policies[-1] if self._policies else None
        verified = _verified_policy(
            self._policy_key,
            revision=len(self._policies) + 1,
            previous=_prior(previous) if previous else None,
        )
        self._policies.append(verified)
        return verified.exact_subject, verified.exact_signed_envelope_bytes

    # ---- what came of it

    @property
    def deployed(self) -> int:
        return self.engine.events.count("deploy")

    def facts(self) -> list[tuple[int, str, str]]:
        return [
            (fact["generation"], fact["lifecycle_state"], fact["outcome"])
            for fact in _lifecycle_facts(self.database)
        ]

    async def close(self) -> None:
        await self.runtime.close_recoveries()
        await self.runtime.close_pending_stops()
        ended = asyncio.Event()
        ended.set()
        await self.runtime.run_engine_supervision(ended)
