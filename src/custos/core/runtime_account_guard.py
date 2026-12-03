"""Hold the account lock across preparation, observation and ownership transfer."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from custos.core.local_runtime_state import (
    PreparedHandoffCommit,
    RuntimeAuthorityRegistry,
    RuntimeAuthoritySnapshot,
    RuntimeLease,
    RuntimeStorageBindings,
    RuntimeStoreIdentity,
)
from custos.core.platform_process_identity import PlatformProcessContext, papertrade_opening_account
from custos.core.runtime_authority import (
    RuntimeAccountIdentity,
    RuntimeAuthorityError,
    RuntimeFenceStale,
)
from custos.core.runtime_handoff import HandoffSourceEvidence
from custos.core.runtime_handoff_commit import HandoffCommitReceipt, HandoffPreparedIdentity
from custos.core.runtime_handoff_flat import HandoffFlatWitness

if TYPE_CHECKING:
    from custos.core.platform_papertrade_stop import PlatformPapertradeStopWitness
    from custos.core.platform_process_fence import PlatformProcessRegistry
    from custos.core.runner_command_intake import VerifiedRunnerCommand
    from custos.core.runner_fact import RunnerStateStore
    from custos.core.runtime_return_commit import PlatformReturnCommitReceipt


@dataclass(frozen=True)
class PreparedRuntimeStore:
    path: Path
    store_id: UUID
    sequence: int


@dataclass(frozen=True)
class PreparedRuntimeClaim:
    control_registry_id: UUID
    account_scope: str
    state: PreparedRuntimeStore | None
    journal: PreparedRuntimeStore | None
    authorization_epoch: int
    run_id: UUID
    permit_digest: str
    expected_authorization_epoch: int
    control_source: Literal["local", "platform"]
    registration: tuple | None
    platform_return: PlatformReturnCommitReceipt | None = None


class HandoffAccountLease:
    """Own the original account lock after the preparation guard exits."""

    def __init__(
        self,
        registry: RuntimeAuthorityRegistry,
        account: RuntimeAccountIdentity,
        descriptor: int,
        release: Callable[[int], None],
        receipt: HandoffCommitReceipt,
        context: PlatformProcessContext,
    ) -> None:
        self._registry = registry
        self._account = account
        self._descriptor = descriptor
        self._release = release
        self._receipt = receipt
        self._context = context
        self._pid = os.getpid()
        self._closed = False
        self._claimed = False
        self._lock = threading.RLock()

    def _require_process(self) -> None:
        if self._pid != os.getpid():
            raise RuntimeFenceStale("handoff account lease belongs to another process")

    def assert_current(self, *, context: PlatformProcessContext | None = None) -> None:
        self._require_process()
        with self._lock:
            if self._closed:
                raise RuntimeFenceStale("handoff account lease is closed")
            if context is not None and context != self._context:
                raise RuntimeFenceStale("handoff account lease belongs to another signed target")
            checkpoint = self._registry._prepare_handoff_commit_locked(
                self._account, self._descriptor
            )
            if checkpoint.committed != self._receipt:
                raise RuntimeFenceStale("committed handoff changed while the account was held")

    def bind_platform_process(self, context: PlatformProcessContext) -> None:
        self._require_process()
        with self._lock:
            if self._claimed or self._context != context:
                raise RuntimeFenceStale("handoff account lock does not authorize this process")
            self.assert_current()
            self._claimed = True

    def require_platform_commit(self, context: PlatformProcessContext) -> HandoffCommitReceipt:
        """Return the original platform ownership receipt while holding its account."""
        self._require_process()
        with self._lock:
            self.assert_current(context=context)
            if not self._claimed:
                raise RuntimeFenceStale("handoff account is not bound to a platform process")
            return self._receipt

    def close(self) -> None:
        self._require_process()
        with self._lock:
            if not self._closed:
                self._closed = True
                self._release(self._descriptor)


class RuntimeAccountGuard:
    """A preparation lock, with no authority to authorize or start a client."""

    def __init__(
        self,
        registry: RuntimeAuthorityRegistry,
        account: RuntimeAccountIdentity,
        descriptor: int,
        release: Callable[[int], None],
    ) -> None:
        self._registry = registry
        self._account = account
        self._descriptor = descriptor
        self._release = release
        self._pid = os.getpid()
        self._lock = threading.RLock()
        self._preparing_thread: int | None = None
        self._closed = False
        self._transferred = False
        self._checkpoint: PreparedRuntimeClaim | None = None
        self._handoff: PreparedHandoffCommit | None = None

    def _require_process(self) -> None:
        if os.getpid() != self._pid:
            raise RuntimeFenceStale("account guard belongs to another process")

    def _require_preparing(self) -> None:
        self._require_process()
        if self._closed or self._transferred:
            raise RuntimeFenceStale("account guard is closed or transferred")
        if self._preparing_thread != threading.get_ident():
            raise RuntimeAuthorityError("account guard requires its preparation context")

    @contextmanager
    def preparation(self):
        self._require_process()
        with self._lock:
            if self._closed or self._transferred or self._preparing_thread is not None:
                raise RuntimeFenceStale("account guard cannot enter preparation again")
            self._preparing_thread = threading.get_ident()
            try:
                yield
            finally:
                self._preparing_thread = None

    def prepare_claim(
        self,
        *,
        run_id: UUID,
        permit_digest: str,
        expected_authorization_epoch: int,
        control_source: Literal["local", "platform"] = "local",
    ) -> PreparedRuntimeClaim:
        self._require_preparing()
        if self._checkpoint is not None or self._handoff is not None:
            raise RuntimeAuthorityError("account guard already has a prepared claim")
        self._checkpoint = self._registry._prepare_claim_locked(
            self._account,
            run_id=run_id,
            permit_digest=permit_digest,
            expected_authorization_epoch=expected_authorization_epoch,
            control_source=control_source,
            lock_descriptor=self._descriptor,
        )
        return self._checkpoint

    def claim(
        self,
        checkpoint: PreparedRuntimeClaim,
        *,
        stores: RuntimeStorageBindings,
        identity_probe: Callable[[Path], RuntimeStoreIdentity] | None = None,
    ) -> RuntimeLease:
        self._require_preparing()
        if checkpoint is not self._checkpoint or checkpoint is None:
            raise RuntimeFenceStale("prepared claim belongs to another guard")
        lease = self._registry._claim_locked(
            self._account,
            checkpoint=checkpoint,
            stores=stores,
            identity_probe=identity_probe,
            lock_descriptor=self._descriptor,
        )
        self._transferred = True
        return lease

    def require_current(self, checkpoint: PreparedRuntimeClaim) -> None:
        """Recheck a held preparation after observation without creating an owner."""
        self._require_preparing()
        if checkpoint is not self._checkpoint or checkpoint is None:
            raise RuntimeFenceStale("prepared claim belongs to another guard")
        current = self._registry._prepare_claim_locked(
            self._account,
            run_id=checkpoint.run_id,
            permit_digest=checkpoint.permit_digest,
            expected_authorization_epoch=checkpoint.expected_authorization_epoch,
            control_source=checkpoint.control_source,
            lock_descriptor=self._descriptor,
        )
        if current != checkpoint:
            raise RuntimeFenceStale("runtime registration changed after preparation")

    def record_verified_flat(
        self,
        source: HandoffSourceEvidence,
        registration: RuntimeAuthoritySnapshot,
        witness: HandoffFlatWitness,
        *,
        maximum_age: int,
    ) -> HandoffFlatWitness:
        self._require_preparing()
        return self._registry._record_verified_flat_locked(
            self._account,
            source,
            registration,
            witness,
            lock_descriptor=self._descriptor,
            maximum_age=maximum_age,
        )

    def prepare_handoff(self) -> PreparedHandoffCommit:
        self._require_preparing()
        if self._checkpoint is not None or self._handoff is not None:
            raise RuntimeAuthorityError("account guard already has prepared evidence")
        self._handoff = self._registry._prepare_handoff_commit_locked(
            self._account, self._descriptor
        )
        return self._handoff

    def require_current_handoff(self, checkpoint: PreparedHandoffCommit) -> None:
        self._require_preparing()
        if checkpoint is not self._handoff:
            raise RuntimeFenceStale("prepared handoff belongs to another guard")
        current = self._registry._prepare_handoff_commit_locked(self._account, self._descriptor)
        if current != checkpoint:
            raise RuntimeFenceStale("handoff source changed during observation")

    def verify_platform_handoff_opening(
        self, context: PlatformProcessContext
    ) -> HandoffCommitReceipt:
        """Check signed opening identity under the original physical account lock."""
        self._require_preparing()
        spec = context.spec
        authority = context.authority
        if papertrade_opening_account(context) != self._account:
            raise RuntimeAuthorityError("platform opening account differs from the held account")

        checkpoint = self._registry._prepare_handoff_commit_locked(self._account, self._descriptor)
        receipt = checkpoint.committed
        if receipt is None:
            raise RuntimeAuthorityError("no committed platform handoff for this account")
        if (
            receipt.request.control_registry_id != self._registry.registry_id
            or receipt.request.target_run_id != authority.deployment_instance_id
            or receipt.prepared.tenant_id != context.tenant_id
            or receipt.prepared.target_runner_id != context.runner_id
            or receipt.prepared.deployment_spec_id != authority.deployment_spec_id
            or receipt.prepared.deployment_spec_sha256 != authority.deployment_spec_digest
            or str(receipt.prepared.promotion_id) != spec.get("promotion_id")
            or authority.generation != 1
            or spec.get("lifecycle_state") != "running"
        ):
            raise RuntimeAuthorityError("platform opening differs from the committed target")
        return receipt

    def claim_platform_handoff_opening(
        self, context: PlatformProcessContext
    ) -> HandoffAccountLease:
        self._require_preparing()
        if self._checkpoint is not None or self._handoff is not None:
            raise RuntimeAuthorityError("account guard already has prepared evidence")
        receipt = self.verify_platform_handoff_opening(context)
        lease = HandoffAccountLease(
            self._registry, self._account, self._descriptor, self._release, receipt, context
        )
        self._transferred = True
        return lease

    def verify_platform_return_source(
        self,
        platform: PlatformProcessRegistry,
        store: RunnerStateStore,
        context: PlatformProcessContext,
        stop: VerifiedRunnerCommand,
    ) -> PlatformPapertradeStopWitness:
        """Read the current retired platform source with the original account held."""
        receipt = self.verify_platform_handoff_opening(context)
        witness = platform._verify_papertrade_return_source(store, context, stop, receipt)
        if self.verify_platform_handoff_opening(context) != receipt:
            raise RuntimeFenceStale("platform handoff changed during source verification")
        return witness

    def commit_handoff(
        self,
        checkpoint: PreparedHandoffCommit,
        prepared: HandoffPreparedIdentity,
        witness: HandoffFlatWitness,
        *,
        maximum_age: int,
    ) -> HandoffCommitReceipt:
        self._require_preparing()
        if checkpoint is not self._handoff or checkpoint is None:
            raise RuntimeFenceStale("prepared handoff belongs to another guard")
        return self._registry._commit_handoff_locked(
            self._account,
            checkpoint,
            prepared,
            witness,
            lock_descriptor=self._descriptor,
            maximum_age=maximum_age,
        )

    def read_platform_return(self, return_transfer_id: UUID) -> PlatformReturnCommitReceipt | None:
        self._require_preparing()
        return self._registry.read_platform_return(self._account, return_transfer_id)

    def commit_platform_return(
        self,
        checkpoint: PreparedHandoffCommit,
        receipt: PlatformReturnCommitReceipt,
        *,
        revalidate: Callable[[], None],
        maximum_age: int,
    ) -> PlatformReturnCommitReceipt:
        self._require_preparing()
        if checkpoint is not self._handoff or checkpoint is None:
            raise RuntimeFenceStale("prepared platform return belongs to another guard")
        return self._registry._commit_platform_return_locked(
            self._account,
            checkpoint,
            receipt,
            lock_descriptor=self._descriptor,
            revalidate=revalidate,
            maximum_age=maximum_age,
        )

    def close(self) -> None:
        self._require_process()
        with self._lock:
            if self._closed or self._transferred:
                return
            if self._preparing_thread is not None:
                raise RuntimeAuthorityError("cannot close an account guard during preparation")
            self._closed = True
            self._release(self._descriptor)
