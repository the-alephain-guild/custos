"""A host-owned observation guard held through the opening SQLite commit."""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from custos.core.opening_inventory_contract import PapertradeCashCapture


@dataclass(frozen=True, slots=True)
class PapertradeOpeningRead:
    token: object
    inventory_digest: str
    capture: PapertradeCashCapture
    risk_increase_until: int


class _OpeningObservationEpoch:
    """A native-free retirement fence shared with the host's owner thread."""

    __slots__ = ("lock", "epoch")

    def __init__(self, lock, epoch):
        self.lock = lock
        self.epoch = epoch


@dataclass(frozen=True, slots=True, init=False)
class PlatformOpeningObservation:
    token: object
    process_lease: object
    _authority: object
    _fence: _OpeningObservationEpoch
    _papertrade_read: PapertradeOpeningRead | None

    def __init__(self, *args, **kwargs):
        raise TypeError("opening observation ownership is allocated by the registered host")

    @classmethod
    def _capture(cls, host, authority, token):
        if threading.get_ident() != host._opening_observation_thread_id:
            cls._retired()
        instance = str(authority.deployment_instance_id)
        with host._opening_observation_lock:
            lease = host._platform_process_leases.get(instance)
            runtime = host._active_nodes.get(instance)
            context = host._runner_fact_contexts.get(instance)
            boundary = host._runner_safety_boundaries.get(instance)
            epoch = host._opening_observation_epochs.get(instance, 0)
            if (
                lease is None
                or runtime is None
                or runtime.task.done()
                or context is None
                or context[0].authority != authority
                or boundary is None
                or host._lifecycle_authorities.get(instance) != lease.authority
                or instance in host._stopping
                or boundary.platform_opening_gate is None
                or boundary.platform_opening_gate._process_lease is not lease
                or token.runtime_identity != id(runtime)
                or token.observation_epoch != epoch
            ):
                cls._retired()
            fence = host._opening_observation_fences.get(instance)
            if fence is None:
                fence = _OpeningObservationEpoch(host._opening_observation_lock, epoch)
                host._opening_observation_fences[instance] = fence
            papertrade_read = host._papertrade_opening_reads.get(instance)
            if papertrade_read is not None and papertrade_read.token != token:
                cls._retired()
            value = object.__new__(cls)
            for field, item in (
                ("token", token),
                ("process_lease", lease),
                ("_authority", authority),
                ("_fence", fence),
                ("_papertrade_read", papertrade_read),
            ):
                object.__setattr__(value, field, item)
            value.assert_current()
            return value

    @staticmethod
    def _retired():
        from custos.core.runner_fact_producer import RunnerFactObservationRetired

        raise RunnerFactObservationRetired("opening observation ownership is retired")

    def assert_current(self):
        with self._fence.lock:
            if self.token.observation_epoch != self._fence.epoch:
                self._retired()
            self.process_lease.assert_current()
            if self._papertrade_read is not None:
                now = time.time()
                self._papertrade_read.capture.require_fresh(now=now)
                if now >= self._papertrade_read.risk_increase_until:
                    self._retired()

    def require_inventory(self, inventory) -> None:
        from custos.core.runner_fact import RunnerStateAuthorityError, _canonical_json_bytes

        capture = inventory["native_capture"]
        if not isinstance(capture, dict) or capture.get("kind") != "papertrade_flat":
            return
        if self._papertrade_read is None or (
            sha256(_canonical_json_bytes(inventory)).hexdigest()
            != self._papertrade_read.inventory_digest
        ):
            raise RunnerStateAuthorityError("Papertrade opening cash differs from the host read")

    @property
    def authority(self):
        return self._authority

    @contextmanager
    def hold(self, authority):
        with self._fence.lock, self.process_lease._state_lock:
            if self.process_lease.authority != authority:
                self._retired()
            self.assert_current()
            yield
