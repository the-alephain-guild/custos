"""Atomic readiness state tied to an active machine credential authority."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any

from custos.core.utc_time import normalize_utc_timestamp

HEALTH_GRACE_SECS = 180.0
_FILE_MODE = 0o600
_DIR_MODE = 0o700


_ACCOUNT_STATES = ("current", "awaiting_probe", "probe_expired", "retrying", "unavailable")


class AccountVerificationHealth:
    """Process-local diagnostics only. A stuck worker cannot report success forever."""

    def __init__(self) -> None:
        self._last = monotonic()
        self._status: str | None = None

    def record(self, status: str) -> None:
        if status not in _ACCOUNT_STATES:
            raise ValueError("invalid account verification status")
        self._last = monotonic()
        self._status = status

    def failed(self) -> None:
        repeated = self.report() in ("retrying", "unavailable")
        self.record("unavailable" if repeated else "retrying")

    def report(self) -> str | None:
        if monotonic() - self._last >= HEALTH_GRACE_SECS:
            return "unavailable"
        return self._status


class _LivePublication:
    """Keep the lock on the published inode until the next atomic replacement."""

    descriptor: int | None = None

    def replace(self, descriptor: int | None) -> None:
        previous, self.descriptor = self.descriptor, descriptor
        if previous is not None:
            os.close(previous)

    def __del__(self) -> None:
        self.replace(None)


@dataclass(frozen=True, slots=True)
class ReadinessFile:
    path: Path
    tenant_id: str
    runner_id: str
    credential_id: str
    credential_version: int
    credential_valid_until: str
    machine_key_id: str
    _publication: _LivePublication = field(
        default_factory=_LivePublication, init=False, repr=False, compare=False
    )

    def mark_ready(
        self,
        *,
        strategy_id: str | None,
        nats_connected: bool,
        deployment_subscription: bool,
        transport_modes: Mapping[str, bool],
        runtime_metrics: Mapping[str, object],
        commands: Mapping[str, str | None] | None = None,
        wallet_readings: Mapping[str, Mapping[str, str | None]] | None = None,
        account_verification: str | None = None,
        live_admission: str = "absent",
        promotion_expires_at: str | None = None,
        runtime_admission: Mapping[str, object] | None = None,
    ) -> None:
        if _expired(self.credential_valid_until):
            self.clear()
            raise RuntimeError("refusing readiness for an expired machine credential")
        mode_state = dict(transport_modes)
        metrics = dict(runtime_metrics)
        ready = bool(
            nats_connected
            and mode_state
            and all(mode_state.values())
            and metrics.get("sqlite_quick_check") == "ok"
            and metrics.get("invalid_transport_authorities") == 0
            and _live_can_run(mode_state, live_admission)
        )
        state = {
            "ready": ready,
            "tenant_id": self.tenant_id,
            "runner_id": self.runner_id,
            "credential_id": self.credential_id,
            "credential_version": self.credential_version,
            "credential_valid_until": self.credential_valid_until,
            "machine_key_id": self.machine_key_id,
            "credential_state": "active",
            "credential_binding_valid": True,
            "strategy_id": strategy_id,
            "nats_connected": nats_connected,
            "deployment_subscription": deployment_subscription,
            "transport_modes": mode_state,
            "runtime_metrics": metrics,
            "live_admission": live_admission,
            "promotion_expires_at": promotion_expires_at,
            "runtime_admission": None if runtime_admission is None else dict(runtime_admission),
        }
        if account_verification is not None:
            if account_verification not in _ACCOUNT_STATES:
                raise ValueError("invalid account verification status")
            state["account_verification"] = account_verification
        if wallet_readings is not None:
            state["wallet_readings"] = {key: dict(row) for key, row in wallet_readings.items()}
            if not _are_wallet_readings(state["wallet_readings"]):
                raise ValueError("invalid wallet health projection")
        if commands is not None:
            state["commands"] = dict(commands)
            if commands_overdue(state):
                state["ready"] = False
        self._atomic_write(
            json.dumps(state, separators=(",", ":")).encode("utf-8"), live="live" in mode_state
        )

    def clear(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        finally:
            self._publication.replace(None)

    def _atomic_write(self, payload: bytes, *, live: bool) -> None:
        self.path.parent.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
        os.chmod(self.path.parent, _DIR_MODE)
        temporary = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        descriptor: int | None = None
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, _FILE_MODE)
            if live:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.write(descriptor, payload) != len(payload):
                raise OSError("incomplete readiness write")
            os.fchmod(descriptor, _FILE_MODE)
            os.fsync(descriptor)
            os.replace(temporary, self.path)
            if live:
                published, descriptor = descriptor, None
                self._publication.replace(published)
            else:
                self._publication.replace(None)
        finally:
            if descriptor is not None:
                os.close(descriptor)
            temporary.unlink(missing_ok=True)


def is_ready_file(path: Path) -> bool:
    state = read_health_file(path)
    return state is not None and is_ready_state(state)


def _read_publication(path: Path) -> dict[str, Any] | None:
    # A crash leaves the last JSON on persistent storage. Only its writer
    # holds an exclusive lock. Concurrent readers can never block each other.
    for _ in range(2):
        with path.open(encoding="utf-8") as stream:
            state = json.load(stream)
            if not isinstance(state, dict):
                return None
            modes = state.get("transport_modes")
            if not isinstance(modes, dict) or "live" not in modes:
                return state
            import fcntl

            published = False
            try:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                published = True
            if os.path.samestat(os.fstat(stream.fileno()), path.stat()):
                return state if published else None
            # The publisher replaced the marker between open and probe.
    return None


def read_health_file(path: Path) -> dict[str, Any] | None:
    try:
        state = _read_publication(path)
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    optional = {"commands", "wallet_readings", "account_verification"}
    if not isinstance(state, dict) or set(state) - optional != set(_FIELDS):
        return None
    if "account_verification" in state and state["account_verification"] not in _ACCOUNT_STATES:
        return None
    if "wallet_readings" in state and not _are_wallet_readings(state["wallet_readings"]):
        return None
    if "commands" in state and not _are_commands(state["commands"]):
        return None
    if not isinstance(state.get("ready"), bool) or not isinstance(
        state.get("nats_connected"), bool
    ):
        return None
    if not isinstance(state.get("credential_state"), str) or not isinstance(
        state.get("credential_binding_valid"), bool
    ):
        return None
    if not isinstance(state.get("credential_version"), int) or state["credential_version"] < 1:
        return None
    for name in ("tenant_id", "runner_id", "credential_id", "machine_key_id"):
        if not isinstance(state.get(name), str) or not state[name]:
            return None
    if not isinstance(state.get("credential_valid_until"), str):
        return None
    strategy_id = state.get("strategy_id")
    if strategy_id is not None and (not isinstance(strategy_id, str) or not strategy_id):
        return None
    subscription = state.get("deployment_subscription")
    if strategy_id is not None and subscription is not True:
        return None
    if not isinstance(subscription, bool):
        return None
    transport_modes = state.get("transport_modes")
    if (
        not isinstance(transport_modes, dict)
        or not transport_modes
        or any(
            mode not in {"sandbox", "testnet", "live"} or not isinstance(connected, bool)
            for mode, connected in transport_modes.items()
        )
    ):
        return None
    metrics = state.get("runtime_metrics")
    if (
        not isinstance(metrics, dict)
        or set(metrics) != set(_RUNTIME_METRIC_FIELDS)
        or metrics.get("schema_version") != "alephain.custos.runner-runtime-metrics.v1"
        or not isinstance(metrics.get("sqlite_quick_check"), str)
    ):
        return None
    if (
        not isinstance(state["live_admission"], str)
        or not state["live_admission"]
        or not isinstance(state["promotion_expires_at"], str | None)
        or not isinstance(state["runtime_admission"], dict | None)
    ):
        return None
    return state


def is_ready_state(state: Mapping[str, Any]) -> bool:
    transport_modes = state["transport_modes"]
    metrics = state["runtime_metrics"]
    return bool(
        state["ready"] is True
        and not commands_overdue(state)
        and state["nats_connected"] is True
        and state["credential_state"] == "active"
        and state["credential_binding_valid"] is True
        and not credential_expired(state)
        and all(transport_modes.values())
        and metrics["sqlite_quick_check"] == "ok"
        and metrics["invalid_transport_authorities"] == 0
        and _live_can_run(transport_modes, str(state["live_admission"]))
    )


def _are_wallet_readings(value: object) -> bool:
    """The local monitor needs neither balances nor account or credential identifiers."""
    if not isinstance(value, dict):
        return False
    for instance, row in value.items():
        if not isinstance(instance, str) or not isinstance(row, dict):
            return False
        if set(row) != {"last_read_at", "reason"}:
            return False
        reason, at = row["reason"], row["last_read_at"]
        if reason not in (
            None,
            "not_followed",
            "account_not_named",
            "not_read_yet",
            "read_failed",
            "venue_refused",
            "credential_refused",
        ):
            return False
        if at is None and reason is None:
            return False
        try:
            if str(uuid.UUID(instance)) != instance:
                return False
            if at is not None:
                if (
                    not isinstance(at, str)
                    or not at.endswith("Z")
                    or normalize_utc_timestamp(at) != at
                ):
                    return False
        except (ValueError, OverflowError):
            return False
    return True


def _are_commands(value: object) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"unheard_since", "unhealthy_from", "reason"}
        and (
            all(v is None for v in value.values())
            or all(isinstance(v, str) and v for v in value.values())
        )
    )


def credential_expired(state: Mapping[str, Any]) -> bool:
    return _expired(str(state["credential_valid_until"]))


def commands_overdue(state: Mapping[str, Any]) -> bool:
    commands = state.get("commands")
    if commands is None:
        return False
    if not _are_commands(commands):
        return True
    deadline = commands["unhealthy_from"]
    return deadline is not None and _expired(deadline)


def _live_can_run(modes: Mapping[str, bool], live_admission: str) -> bool:
    """A runner for live only is of no use while live is closed. Other modes still are."""
    return set(modes) != {"live"} or live_admission == "accepted"


_FIELDS = (
    "ready",
    "tenant_id",
    "runner_id",
    "credential_id",
    "credential_version",
    "credential_valid_until",
    "machine_key_id",
    "credential_state",
    "credential_binding_valid",
    "strategy_id",
    "nats_connected",
    "deployment_subscription",
    "transport_modes",
    "runtime_metrics",
    "live_admission",
    "promotion_expires_at",
    "runtime_admission",
)

_RUNTIME_METRIC_FIELDS = (
    "schema_version",
    "collected_at",
    "database_bytes",
    "wal_bytes",
    "disk_free_bytes",
    "sqlite_quick_check",
    "pending_fact_batches",
    "oldest_pending_fact_age_seconds",
    "fact_publish_attempts",
    "published_fact_batches",
    "last_fact_puback_age_seconds",
    "desired_deployments",
    "desired_applied_drift",
    "oldest_desired_applied_drift_age_seconds",
    "quarantined_deployments",
    "restart_count_total",
    "in_progress_commands",
    "overdue_in_progress_commands",
    "command_outcomes",
    "terminal_command_outcomes",
    "last_command_outcome_age_seconds",
    "policy_heads",
    "expired_policy_heads",
    "next_policy_expiry_seconds",
    "artifact_cache_bytes",
    "artifact_activation_bytes",
    "active_artifacts",
    "quarantined_artifacts",
    "transport_authorities",
    "invalid_transport_authorities",
    "next_transport_expiry_seconds",
)


def _expired(value: str) -> bool:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return True
    return parsed.tzinfo is None or parsed.astimezone(UTC) <= datetime.now(UTC)
