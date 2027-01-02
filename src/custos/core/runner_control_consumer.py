"""Consume the one signed control-plane runner-control stream.

The control plane makes the consumer and may take it away, and the client does not notice. So
the broker is asked every few seconds whether it is still the agreed one and how much it has
left for the runner. Where it is gone it is bound again, for as long as that takes; the engines
run on meanwhile, and the health check is told since when a command may have been missed. A
consumer that was made anew brings everything again that the stream holds. What was decided
before stays decided: the store knows every command and policy it was given. What the stream no
longer holds the runner cannot know of, and says so.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from nats.errors import ConnectionClosedError
from nats.errors import Error as NatsError

from custos.contracts.crucible_runner_safety_policy import (
    SUBJECT_PREFIX as RUNNER_POLICY_SUBJECT_PREFIX,
)
from custos.contracts.crucible_runner_safety_policy import (
    CrucibleRunnerSafetyPolicyAuthenticator,
    RunnerAggregateCapPolicyV1,
    RunnerSafetyPolicyVerificationError,
)
from custos.core.log import get_logger
from custos.core.nats_client import ControlBacklog, CrucibleNatsClient
from custos.core.nats_transport import (
    RUNNER_OPENING_RELEASE_SUBJECT_PREFIX,
    RunnerNatsTransportError,
)
from custos.core.push_consumer import ANSWER_SECS, ANSWERS_MISSED, ASK_SECS, ConsumerLost
from custos.core.readiness import HEALTH_GRACE_SECS
from custos.core.runner_command_intake import (
    CommandVerificationError,
    CrucibleRunnerCommandAuthenticator,
)
from custos.core.runner_command_runtime import RunnerCommandRuntimeCoordinator
from custos.core.runner_fact import (
    RunnerPolicyIdentityDecision,
    RunnerStateAuthorityError,
    RunnerStateStore,
)
from custos.core.runner_safety_policy import log_runner_policy_decision
from custos.core.runner_safety_policy_report import PolicyOutcome, RunnerSafetyPolicyReporter

log = get_logger("custos.runner-control")

_POLL_SECS: Final = 0.5
# How long a new subscription may take, with a new connection where the last one is gone.
_BIND_SECS: Final = 10.0
_STILL_AT_IT: Final = "an earlier message is still being dealt with"
_HAS_SOME_LEFT: Final = "the broker has messages for the runner that have not been dealt with"


@dataclass(slots=True)
class JetStreamCommandDelivery:
    """Narrow inbound command delivery port over one nats-py message."""

    message: Any
    # Whether the broker was told that it need not bring this one again.
    settled: bool = field(default=False, init=False)

    @property
    def subject(self) -> str:
        return str(self.message.subject)

    @property
    def data(self) -> bytes:
        return bytes(self.message.data)

    @property
    def delivered_count(self) -> int:
        return int(self.message.metadata.num_delivered)

    @property
    def delivery_id(self) -> str:
        metadata = self.message.metadata
        return f"{metadata.stream}:{metadata.consumer}:{metadata.sequence.stream}"

    @property
    def stream_sequence(self) -> int:
        return int(self.message.metadata.sequence.stream)

    async def ack(self) -> None:
        await self.message.ack()
        self.settled = True

    async def nak(self, delay: float | None = None) -> None:
        await self.message.nak(delay=delay)

    async def term(self) -> None:
        await self.message.term()
        self.settled = True

    async def in_progress(self) -> None:
        await self.message.in_progress()


@dataclass(frozen=True, slots=True)
class _Moment:
    """On the clock that only goes forward, and by the calendar."""

    clock: float = field(default_factory=time.monotonic)
    at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(slots=True)
class _Hearing:
    """What is known of the commands of one mode.

    The broker is hardly ever found with nothing left where there is always something new, and a
    runner that keeps up is well all the same. So what counts is how long the oldest message has
    been waiting. The consumer brings them in their order, one at a time. Whatever was published
    before the broker was asked is dealt with, then, once as many messages are as it had left at
    that moment. That takes no clock but the runner's own."""

    bound: bool = True
    # The last moment of which it is known that all there was then has been dealt with, and what
    # keeps a later one from being known.
    heard_all: _Moment = field(default_factory=_Moment)
    reason: str = _STILL_AT_IT
    # How many messages were dealt with, and the number the last of them has in its stream.
    done: int = 0
    last: int = 0
    # The moments the broker was asked at, each with the count at which it is caught up with.
    open: deque[tuple[int, _Moment]] = field(default_factory=deque)
    consumer_made_at: datetime | None = None
    caught_up: bool = False
    progress: asyncio.Event = field(default_factory=asyncio.Event)
    # A drop below the startup count proves a message went away without a
    # settlement here. Later traffic cannot repair that loss of evidence.
    lowest_total: int | None = None

    def left_at(self, moment: _Moment, backlog: ControlBacklog) -> None:
        if backlog.consumer_made_at != self.consumer_made_at:
            # Another one begins from the start, and another stream has numbers of its own. What
            # it brings again does not stand for what the one before had left.
            # The first poll can follow a delivery. Keep its sequence so
            # redelivery cannot stand in for another command in the queue.
            if self.consumer_made_at is not None:
                self.last = 0
            self.consumer_made_at = backlog.consumer_made_at
            self.open.clear()
            self.caught_up = False
            self.progress.set()
        count = self.done + backlog.messages
        if self.lowest_total is None or count < self.lowest_total:
            self.lowest_total = count
            self.progress.set()
        # A later moment that is caught up with no later says more. Messages can also go from
        # the stream without the runner, and are not waited for.
        while self.open and self.open[-1][0] >= count:
            self.open.pop()
        self.open.append((count, moment))
        self._catch_up()

    def dealt_with(self, stream_sequence: int) -> None:
        """One message that will not come again. Should it all the same, it does not count for
        one of those that follow it."""
        if stream_sequence <= self.last:
            return
        self.last = stream_sequence
        self.done += 1
        self._catch_up()
        self.progress.set()

    def _catch_up(self) -> None:
        while self.open and self.open[0][0] <= self.done:
            _, self.heard_all = self.open.popleft()
            self.caught_up = True


@dataclass(frozen=True, slots=True)
class CommandChannelStatus:
    overdue_since: datetime | None = None
    confirmed: bool = False


class RunnerControlConsumerV1:
    """Dispatch signed events from the existing exact-mode durable."""

    def __init__(
        self,
        *,
        command_runtime: RunnerCommandRuntimeCoordinator,
        policy_authenticator: CrucibleRunnerSafetyPolicyAuthenticator,
        state_store: RunnerStateStore,
        on_policy_committed: Callable[[str], Awaitable[None]] | None = None,
        opening_release_authenticator: CrucibleRunnerCommandAuthenticator | None = None,
        ask_secs: float = ASK_SECS,
        health_grace_secs: float = HEALTH_GRACE_SECS,
        policy_reporter: RunnerSafetyPolicyReporter | None = None,
    ) -> None:
        self._command_runtime = command_runtime
        self._policy_authenticator = policy_authenticator
        self._state_store = state_store
        self._on_policy_committed = on_policy_committed
        self._opening_release_authenticator = opening_release_authenticator
        self._policy_reporter = policy_reporter
        self._ask_secs = ask_secs
        self._health_grace = timedelta(seconds=health_grace_secs)
        self._hearing: dict[str, _Hearing] = {}

    @property
    def bound(self) -> bool:
        """Whether every mode has its subscription, by what was last known."""
        return bool(self._hearing) and all(each.bound for each in self._hearing.values())

    async def wait_for_startup(self, client: CrucibleNatsClient) -> bool:
        """Wait for the commands already at the broker before resuming a stored run.

        With one outstanding delivery, distinct settled messages consume the
        initial backlog in order. A newer consumer cannot attest to the old one.
        Never wait for this in the command handler itself.
        """
        initial = client.startup_backlog
        if initial is None or client.consumer_replaced_at is not None:
            return False
        if not initial.messages:
            return True
        hearing = self._hearing[client.trading_mode]
        while True:
            if client.consumer_replaced_at is not None or (
                hearing.lowest_total is not None and hearing.lowest_total < initial.messages
            ):
                return False
            if hearing.done >= initial.messages:
                try:
                    seen = await client.control_backlog()
                except Exception as exc:  # noqa: BLE001 - wait for the consumer to rebind
                    log.warning(
                        "startup_backlog_unconfirmed",
                        trading_mode=client.trading_mode,
                        error_type=type(exc).__name__,
                    )
                    await asyncio.sleep(self._ask_secs)
                    continue
                return (
                    client.consumer_replaced_at is None
                    and seen.consumer_made_at == initial.consumer_made_at
                )
            hearing.progress.clear()
            await hearing.progress.wait()

    def channel_status(self, mode: str) -> CommandChannelStatus:
        """Only progress observed on this mode can end its interruption."""
        hearing = self._hearing.get(mode)
        if hearing is None:
            return CommandChannelStatus()
        if time.monotonic() - hearing.heard_all.clock < ANSWERS_MISSED * self._ask_secs:
            return CommandChannelStatus(confirmed=hearing.bound and hearing.caught_up)
        if datetime.now(UTC) >= hearing.heard_all.at + self._health_grace:
            return CommandChannelStatus(overdue_since=hearing.heard_all.at)
        return CommandChannelStatus()

    def commands(self) -> dict[str, str | None]:
        """What the health check is to know: since when a command may have been missed, if that
        has lasted too long. The grace runs from the last moment up to which all had been heard.
        Of several modes it is the one that has waited the longest."""
        mode, longest = min(
            self._hearing.items(), key=lambda item: item[1].heard_all.clock, default=(None, None)
        )
        if (
            longest is None
            or time.monotonic() - longest.heard_all.clock < ANSWERS_MISSED * self._ask_secs
        ):
            return {"unheard_since": None, "unhealthy_from": None, "reason": None}
        return {
            "unheard_since": longest.heard_all.at.isoformat(),
            "unhealthy_from": (longest.heard_all.at + self._health_grace).isoformat(),
            "reason": f"{mode}: {longest.reason}",
        }

    async def run(
        self,
        *,
        client: CrucibleNatsClient,
        subscription: Any,
        stop: asyncio.Event,
    ) -> None:
        """Take commands until told to stop, outliving the consumer and the connection."""
        hearing = self._hearing[client.trading_mode] = _Hearing()
        ask_at = time.monotonic() + self._ask_secs
        while not stop.is_set():
            try:
                message = await subscription.next_msg(timeout=_POLL_SECS)
            except TimeoutError:
                message = None
            except ConnectionClosedError:
                message, ask_at = None, 0.0
            if stop.is_set():
                return
            if message is not None:
                delivery = JetStreamCommandDelivery(message)
                try:
                    await self._process(client, delivery)
                except NatsError as exc:
                    # The answer to the message did not get out. The message comes again, and
                    # what was decided for it is in the store.
                    log.warning(
                        "runner_control_settlement_failed",
                        trading_mode=client.trading_mode,
                        error_type=type(exc).__name__,
                    )
                if delivery.settled:
                    hearing.dealt_with(delivery.stream_sequence)
            if time.monotonic() < ask_at:
                continue
            try:
                await self._ask_what_is_left(client, hearing)
            except ConsumerLost as lost:
                subscription = await self._bind_again(client, subscription, hearing, lost, stop)
            ask_at = time.monotonic() + self._ask_secs

    async def _process(
        self, client: CrucibleNatsClient, delivery: JetStreamCommandDelivery
    ) -> None:
        if delivery.subject.startswith(f"{RUNNER_POLICY_SUBJECT_PREFIX}."):
            await self._process_policy(client, delivery)
            return
        if delivery.subject.startswith(f"{RUNNER_OPENING_RELEASE_SUBJECT_PREFIX}."):
            await self._process_opening_release(client, delivery)
            return
        result = await self._command_runtime.process(delivery)
        log.info(
            "runner_command_processed",
            status=result.status.value,
            reason_code=result.reason_code or "none",
            delivery_count=delivery.delivered_count,
        )

    async def _ask_what_is_left(self, client: CrucibleNatsClient, hearing: _Hearing) -> None:
        asked = _Moment()
        try:
            backlog = await client.control_backlog()
        except ConsumerLost:
            raise
        except Exception as exc:  # noqa: BLE001 - asked again, and health says that it takes long
            hearing.reason = f"the broker does not answer ({type(exc).__name__})"
            log.warning(
                "runner_control_not_heard_out",
                trading_mode=client.trading_mode,
                error_type=type(exc).__name__,
            )
            return
        hearing.left_at(asked, backlog)
        hearing.reason = _HAS_SOME_LEFT if backlog.messages else _STILL_AT_IT

    async def _bind_again(
        self,
        client: CrucibleNatsClient,
        gone: Any,
        hearing: _Hearing,
        lost: ConsumerLost,
        stop: asyncio.Event,
    ) -> Any:
        """Another subscription to the consumer that was agreed on, for however long it takes
        the control plane to make it again: an engine may be running."""
        hearing.bound, hearing.reason = False, str(lost)
        log.error(
            "runner_control_subscription_lost",
            trading_mode=client.trading_mode,
            reason=str(lost),
        )
        # First, or a consumer that comes back would deliver everything twice.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(gone.unsubscribe(), timeout=ANSWER_SECS)
        while not stop.is_set():
            try:
                made = await asyncio.wait_for(client.bind_control_again(), timeout=_BIND_SECS)
            except Exception as exc:  # noqa: BLE001 - tried again, and health says so
                hearing.reason = f"{lost}, and it could not be bound again ({type(exc).__name__})"
                log.warning(
                    "runner_control_bind_failed",
                    trading_mode=client.trading_mode,
                    error_type=type(exc).__name__,
                )
            else:
                hearing.bound = True
                hearing.progress.set()
                log.info("runner_control_bound_again", trading_mode=client.trading_mode)
                return made
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self._ask_secs)
        return gone

    async def _process_opening_release(self, client: CrucibleNatsClient, message: Any) -> None:
        try:
            subject = str(message.subject)
            client.assert_opening_release_binding(subject)
            if self._opening_release_authenticator is None:
                raise RunnerNatsTransportError("opening release authenticator is unavailable")
            await self._state_store.record_opening_release(
                self._opening_release_authenticator,
                subject=subject,
                signed_envelope=bytes(message.data),
            )
        except (
            CommandVerificationError,
            RunnerNatsTransportError,
            RunnerStateAuthorityError,
        ) as exc:
            log.warning("runner_opening_release_rejected", error_type=type(exc).__name__)
            await message.term()
            return
        except Exception as exc:  # noqa: BLE001 - local durability failure is retryable
            log.warning("runner_opening_release_commit_failed", error_type=type(exc).__name__)
            await message.nak(delay=10.0)
            return
        await message.ack()

    async def _process_policy(self, client: CrucibleNatsClient, message: Any) -> None:
        try:
            verified = self._policy_authenticator.verify(
                subject=str(message.subject),
                signed_envelope_bytes=bytes(message.data),
            )
            client.assert_policy_binding(str(message.subject), verified.policy)
        except (RunnerSafetyPolicyVerificationError, RunnerNatsTransportError, ValueError) as exc:
            reason_code = getattr(exc, "reason_code", "transport_binding_invalid")
            log.error(
                "runner_safety_policy_rejected",
                reason_code=reason_code,
                error_type=type(exc).__name__,
            )
            await message.term()
            await self._report_policy(message, "refused", reason_code=str(reason_code))
            return
        try:
            result = await self._state_store.record_verified_runner_safety_policy(verified)
        except RunnerStateAuthorityError as exc:
            log.error("runner_safety_policy_refused", reason_code="store_refused", reason=str(exc))
            await message.term()
            await self._report_policy(
                message, "refused", policy=verified.policy, reason_code="store_refused"
            )
            return
        except Exception as exc:  # noqa: BLE001 - local durability failure is retryable
            log.warning(
                "runner_safety_policy_commit_failed",
                error_type=type(exc).__name__,
            )
            await message.nak(delay=10.0)
            return
        # The channel delivers nothing else until this message is settled, a stop
        # included, so only a failure that another delivery can cure is put back.
        log_runner_policy_decision(verified.policy, result)
        if result.decision is RunnerPolicyIdentityDecision.SUPERSEDED:
            await message.ack()
            await self._report_policy(message, "superseded", policy=verified.policy)
            return
        if result.decision is RunnerPolicyIdentityDecision.CONFLICT:
            await message.term()
            await self._report_policy(
                message, "refused", policy=verified.policy, reason_code=result.reason_code
            )
            return
        await self._notify_policy_committed(verified)
        await message.ack()
        if result.decision is RunnerPolicyIdentityDecision.NEWER:
            gap = verified.policy.revision > (result.recorded_revision or 0) + 1
            await self._report_policy(
                message, "accepted_with_gap" if gap else "accepted", policy=verified.policy
            )

    async def _report_policy(
        self,
        message: Any,
        outcome: PolicyOutcome,
        *,
        policy: RunnerAggregateCapPolicyV1 | None = None,
        reason_code: str | None = None,
    ) -> None:
        # Only once the message is settled: a report must not hold back the next one.
        if self._policy_reporter is not None:
            await self._policy_reporter.received(
                str(message.subject).rpartition(".")[2],
                bytes(message.data),
                outcome,
                policy=policy,
                reason_code=reason_code,
            )

    async def _notify_policy_committed(self, verified: Any) -> None:
        """Tell the live boundaries about a policy that is already durable.

        The order matters: a boundary told to adopt a policy whose commit failed
        would point at a head that is not there. A failure here must stay loud
        but must not nak - the policy is on disk, and redelivery would only
        record it again while the boundaries stay just as stale.
        """
        if self._on_policy_committed is None:
            return
        trading_mode = str(verified.policy.trading_mode)
        try:
            await self._on_policy_committed(trading_mode)
        except Exception as exc:  # noqa: BLE001 - a stale boundary must not undo a commit
            log.error(
                "runner_policy_renewal_notification_failed",
                trading_mode=trading_mode,
                error_type=type(exc).__name__,
            )


__all__ = ["JetStreamCommandDelivery", "RunnerControlConsumerV1"]
