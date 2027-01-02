"""Inbound-only Crucible control transport over an existing runner-control durable."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from nats.js.api import AckPolicy, DeliverPolicy, ReplayPolicy

from custos.core.log import get_logger
from custos.core.nats_transport import (
    RUNNER_OPENING_RELEASE_SUBJECT_PREFIX,
    RunnerNatsConnectionProfile,
    RunnerNatsTransportError,
)
from custos.core.push_consumer import ConsumerLost, delivering_consumer

log = get_logger("custos.runner-control")


@dataclass(frozen=True, slots=True)
class ControlBacklog:
    """What the agreed consumer had left for this runner when the broker was asked."""

    # Those that wait, and the one that is under way.
    messages: int
    consumer_made_at: datetime


@dataclass
class CrucibleNatsClient:
    """Bind, but never create, the exact tenant, runner and mode consumer."""

    connection_profile: RunnerNatsConnectionProfile
    tenant_id: str
    runner_id: str
    machine_credential: Any
    _nc: Any = field(default=None, init=False, repr=False)
    _js: Any = field(default=None, init=False, repr=False)
    _jsm: Any = field(default=None, init=False, repr=False)
    _consumer_made_at: datetime | None = field(default=None, init=False, repr=False)
    consumer_replaced_at: datetime | None = field(default=None, init=False)
    startup_backlog: ControlBacklog | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self.machine_credential.assert_active()
        runner_id = UUID(self.runner_id)
        if (
            self.machine_credential.tenant_id != self.tenant_id
            or self.machine_credential.runner_id != runner_id
            or self.connection_profile.tenant_id != self.tenant_id
            or self.connection_profile.runner_id != runner_id
        ):
            raise ValueError("runner NATS authority does not match tenant/runner identity")
        self.connection_profile.assert_active()

    async def connect(self) -> None:
        self.machine_credential.assert_active()
        self.connection_profile.assert_active()
        self._nc = await self.connection_profile.connect(
            name=(
                f"custos-control-{self.tenant_id}-{self.runner_id}-"
                f"{self.connection_profile.trading_mode}"
            )
        )
        self._js = self._nc.jetstream()
        self._jsm = self._js

    async def close(self) -> None:
        if self._nc is not None and not self._nc.is_closed:
            await self._nc.drain()
        self._nc = None
        self._js = None
        self._jsm = None

    @property
    def is_connected(self) -> bool:
        return bool(
            self._nc is not None
            and getattr(self._nc, "is_connected", False)
            and not getattr(self._nc, "is_closed", False)
        )

    async def subscribe_control(self) -> Any:
        self.machine_credential.assert_active()
        self.connection_profile.assert_active()
        if self._js is None or self._jsm is None:
            raise RuntimeError("NATS subscribe attempted before connect")
        expected = self.connection_profile.durable_config
        stream = str(expected["stream_name"])
        durable = str(expected["durable_name"])
        info = await self._jsm.consumer_info(stream, durable)
        config = info.config
        _assert_existing_consumer(config, expected)
        self._notice_another_consumer(info.created)
        # A reconnect cannot replace the backlog observed at process startup.
        if self.startup_backlog is None:
            counts = (info.num_pending, info.num_ack_pending)
            if any(type(count) is not int or count < 0 for count in counts):
                raise RunnerNatsTransportError("missing initial control backlog")
            self.startup_backlog = ControlBacklog(sum(counts), info.created)
        return await self._js.subscribe_bind(
            stream=stream,
            config=config,
            consumer=durable,
            manual_ack=True,
        )

    async def bind_control_again(self) -> Any:
        """Another subscription, by the same checks as the first one."""
        if self._nc is None or self._nc.is_closed:
            await self.connect()
        return await self.subscribe_control()

    async def control_backlog(self) -> ControlBacklog:
        """What the broker holds for this runner that was not dealt with. Raises
        ``ConsumerLost`` where the agreed consumer does not deliver to it any more."""
        expected = self.connection_profile.durable_config
        info = await delivering_consumer(
            self._jsm, str(expected["stream_name"]), str(expected["durable_name"])
        )
        try:
            _assert_existing_consumer(info.config, expected)
        except RunnerNatsTransportError as exc:
            raise ConsumerLost(str(exc)) from exc
        self._notice_another_consumer(info.created)
        return ControlBacklog(
            messages=(info.num_pending or 0) + (info.num_ack_pending or 0),
            consumer_made_at=info.created,
        )

    def _notice_another_consumer(self, made_at: datetime) -> None:
        """Say that this is not the consumer the runner had before, also where it was replaced
        between two looks. Its stream may be another one too, which the runner may not ask. What
        the old one held and the runner had not read is gone with it then, and only the control
        plane can tell what that was."""
        before, self._consumer_made_at = self._consumer_made_at, made_at
        if before is None or before == made_at:
            return
        self.consumer_replaced_at = made_at
        log.error(
            "runner_control_consumer_replaced",
            trading_mode=self.trading_mode,
            previously_made_at=before.isoformat(),
            made_at=made_at.isoformat(),
            detail=(
                "commands published before made_at that are without an outcome may be "
                "lost, a stop among them; the control plane has to compare what it published "
                "with the outcomes and publish the missing commands again"
            ),
        )

    @property
    def trading_mode(self) -> str:
        return self.connection_profile.trading_mode

    def assert_command_binding(self, subject: str, command: Any) -> None:
        """Bind the broker subject and verified payload to this exact-mode session."""

        expected_subjects = list(self.connection_profile.durable_config["filter_subjects"])
        if len(expected_subjects) not in (2, 3) or expected_subjects[0] != subject:
            raise RunnerNatsTransportError(
                "runner command subject is outside the exact runner-control mode authority"
            )
        if getattr(command, "trading_mode", None) != self.connection_profile.trading_mode:
            raise RunnerNatsTransportError(
                "runner command payload mode differs from the authenticated session"
            )

    def assert_policy_binding(self, subject: str, policy: Any) -> None:
        """Bind the runner-safety policy subject and verified body to this exact-mode session."""

        expected_subjects = list(self.connection_profile.durable_config["filter_subjects"])
        if len(expected_subjects) not in (2, 3) or expected_subjects[1] != subject:
            raise RunnerNatsTransportError(
                "runner policy subject is outside the exact runner-control mode authority"
            )
        if getattr(policy, "trading_mode", None) != self.connection_profile.trading_mode:
            raise RunnerNatsTransportError(
                "runner policy payload mode differs from the authenticated session"
            )

    def assert_opening_release_binding(self, subject: str) -> None:
        """Require the release subject on the authenticated control durable."""
        mode = self.connection_profile.trading_mode
        runner = self.connection_profile.runner_id
        expected = f"{RUNNER_OPENING_RELEASE_SUBJECT_PREFIX}.{self.tenant_id}.{runner}.{mode}"
        subjects = self.connection_profile.durable_config["filter_subjects"]
        if len(subjects) != 3 or subjects[2] != expected or subject != expected:
            raise RunnerNatsTransportError(
                "opening release subject is outside the exact runner-control mode authority"
            )


def _enum_value(value: object) -> object:
    return getattr(value, "value", value)


def _assert_existing_consumer(config: Any, expected: Any) -> None:
    filters = list(config.filter_subjects or ())
    if not filters and config.filter_subject:
        filters = [config.filter_subject]
    actual = {
        "durable_name": config.durable_name,
        "delivery_subject": config.deliver_subject,
        "filter_subjects": filters,
        "deliver_policy": _enum_value(config.deliver_policy),
        "ack_policy": _enum_value(config.ack_policy),
        "replay_policy": _enum_value(config.replay_policy),
        "max_ack_pending": config.max_ack_pending,
    }
    required = {
        "durable_name": expected["durable_name"],
        "delivery_subject": expected["delivery_subject"],
        "filter_subjects": list(expected["filter_subjects"]),
        "deliver_policy": DeliverPolicy.ALL.value,
        "ack_policy": AckPolicy.EXPLICIT.value,
        "replay_policy": ReplayPolicy.INSTANT.value,
        "max_ack_pending": 1,
    }
    if actual != required:
        raise RunnerNatsTransportError(
            "existing runner-control durable does not match signed authority"
        )
