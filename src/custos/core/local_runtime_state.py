"""Durable host-local account fences; this module never grants trading readiness."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid4

from custos.core.runtime_authority import (
    RuntimeAccountIdentity,
    RuntimeAccountOccupied,
    RuntimeAuthorityError,
    RuntimeFence,
    RuntimeFenceStale,
    RuntimeStorageUnavailable,
)
from custos.core.runtime_handoff import (
    HandoffSourceEvidence,
    RuntimeHandoffConflict,
    RuntimeHandoffRequest,
    SourceSessionWitness,
    SourceStopWitness,
    persist_drain,
    persist_source_session,
    persist_source_stop,
    read_drain,
    read_source_sessions,
    read_source_stop,
    require_unused_transfer_id,
)
from custos.core.runtime_handoff_commit import (
    HandoffCommitReceipt,
    HandoffPreparedIdentity,
    persist_handoff_commit,
    read_handoff_commit,
)
from custos.core.runtime_handoff_flat import (
    HandoffFlatWitness,
    export_source_boundary,
    persist_flat_witness,
    read_flat_witness,
)
from custos.core.runtime_return_commit import (
    PlatformReturnCommitReceipt,
    archive_outbound_handoff,
    read_platform_return,
    require_fresh_return_stores,
)

if TYPE_CHECKING:
    from custos.core.runtime_account_guard import PreparedRuntimeClaim

_LOCK_DESCRIPTORS: set[int] = set()
_LOCK_DESCRIPTOR_GUARD = threading.RLock()


def _close_inherited_locks() -> None:
    # Closing a fork copy is safe; LOCK_UN would also unlock the parent's copy.
    for descriptor in tuple(_LOCK_DESCRIPTORS):
        try:
            os.close(descriptor)
        except OSError as error:
            # Another registered child hook may already have closed this descriptor.
            if error.errno != errno.EBADF:
                # Do not leave a child alive with an unknown inherited account lock.
                os._exit(70)
    _LOCK_DESCRIPTORS.clear()
    _LOCK_DESCRIPTOR_GUARD.release()


os.register_at_fork(
    before=_LOCK_DESCRIPTOR_GUARD.acquire,
    after_in_parent=_LOCK_DESCRIPTOR_GUARD.release,
    after_in_child=_close_inherited_locks,
)


def _release_lock(descriptor: int, *, unlock: bool = False) -> None:
    with _LOCK_DESCRIPTOR_GUARD:
        try:
            if unlock:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            try:
                os.close(descriptor)
            finally:
                _LOCK_DESCRIPTORS.discard(descriptor)


@dataclass(frozen=True)
class RuntimeStoreIdentity:
    store_id: UUID
    sequence: int

    def __post_init__(self) -> None:
        if (
            not isinstance(self.store_id, UUID)
            or type(self.sequence) is not int
            or self.sequence < 0
        ):
            raise RuntimeStorageUnavailable("runtime store identity or sequence is invalid")


@dataclass(frozen=True)
class BoundRuntimeStore:
    path: Path
    store_id: UUID


@dataclass(frozen=True)
class RuntimeStorageBindings:
    state: BoundRuntimeStore
    journal: BoundRuntimeStore


@dataclass(frozen=True)
class RuntimeAuthoritySnapshot:
    run_id: UUID
    control_source: str
    authorization_epoch: int
    process_generation: int
    owner_id: UUID | None
    phase: str


@dataclass(frozen=True)
class RuntimeAuthorityObservation:
    registration: RuntimeAuthoritySnapshot | None
    lock_state: Literal["held", "free", "absent"]


@dataclass(frozen=True)
class PreparedHandoffCommit:
    source: HandoffSourceEvidence
    registration: RuntimeAuthoritySnapshot
    source_registration_sha256: str
    recorded_flat: HandoffFlatWitness
    boundary: bytes
    committed: HandoffCommitReceipt | None


class RuntimeAuthorityRegistry:
    """Persist internal ownership, independently of permit and venue validation."""

    def __init__(
        self,
        root: Path,
        identity_probe: Callable[[Path], RuntimeStoreIdentity],
        *,
        read_only: bool = False,
    ) -> None:
        self.root = root.resolve()
        self.path = self.root / "registry.sqlite3"
        self._marker = self.root / "registry.identity"
        self._probe = identity_probe
        self._read_only = read_only
        try:
            self.registry_id = UUID(self._marker.read_text().strip())
        except (OSError, ValueError) as error:
            raise RuntimeStorageUnavailable("authority registry marker is invalid") from error

    @classmethod
    def initialize(
        cls, root: Path, *, identity_probe: Callable[[Path], RuntimeStoreIdentity]
    ) -> RuntimeAuthorityRegistry:
        root = Path(root)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        cls._require_private_root(root)
        if any(root.iterdir()):
            raise RuntimeStorageUnavailable("control directory already contains state")
        registry_id = uuid4()
        marker = root / "registry.identity"
        descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(str(registry_id) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        descriptor = os.open(root / "registry.sqlite3", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(descriptor)
        connection = sqlite3.connect(root / "registry.sqlite3")
        try:
            connection.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=FULL;
                CREATE TABLE registry_meta (
                    schema_version INTEGER NOT NULL CHECK(schema_version=1),
                    registry_id TEXT NOT NULL
                );
                CREATE TABLE account_authority (
                    scope TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    control_source TEXT NOT NULL CHECK(control_source IN ('local','platform')),
                    permit_digest TEXT NOT NULL,
                    authorization_epoch INTEGER NOT NULL,
                    process_generation INTEGER NOT NULL,
                    owner_id TEXT,
                    phase TEXT NOT NULL CHECK(phase IN ('recovery_required','retired')),
                    stores TEXT NOT NULL,
                    lock_device TEXT NOT NULL,
                    lock_inode TEXT NOT NULL
                );
                """
            )
            connection.execute("INSERT INTO registry_meta VALUES (1,?)", (str(registry_id),))
            connection.commit()
        finally:
            connection.close()
        descriptor = os.open(root, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return cls.open(root, identity_probe=identity_probe)

    @staticmethod
    def _require_private_root(root: Path) -> None:
        metadata = root.stat()
        if metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
            raise RuntimeStorageUnavailable("control directory must be private to its owner")

    @classmethod
    def open(
        cls,
        root: Path,
        *,
        identity_probe: Callable[[Path], RuntimeStoreIdentity],
        read_only: bool = False,
    ) -> RuntimeAuthorityRegistry:
        root = Path(root)
        if (
            not (root / "registry.identity").is_file()
            or not (root / "registry.sqlite3").is_file()
            or (root / "registry.identity").is_symlink()
            or (root / "registry.sqlite3").is_symlink()
        ):
            raise RuntimeStorageUnavailable("registered authority storage is missing")
        cls._require_private_root(root)
        registry = cls(root, identity_probe, read_only=read_only)
        with registry._transaction():
            pass
        return registry

    @contextmanager
    def _transaction(self, *, read_only: bool = False):
        read_only = read_only or self._read_only
        self._require_private_root(self.root)
        if (
            not self.path.is_file()
            or not self._marker.is_file()
            or self.path.is_symlink()
            or self._marker.is_symlink()
        ):
            raise RuntimeStorageUnavailable("registered authority storage is missing")
        with self.path.open("rb") as stream:
            if stream.read(16) != b"SQLite format 3\x00":
                raise RuntimeStorageUnavailable("registered authority database is not initialized")
        mode = "ro" if read_only else "rw"
        connection = sqlite3.connect(
            f"{self.path.as_uri()}?mode={mode}", uri=True, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        try:
            if read_only:
                connection.execute("BEGIN")
            else:
                connection.execute("PRAGMA synchronous=FULL")
                connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM registry_meta").fetchall()
            if (
                len(row) != 1
                or row[0]["schema_version"] not in (1, 2, 3, 4, 5, 6, 7)
                or row[0]["registry_id"] != str(self.registry_id)
                or self._marker.read_text().strip() != str(self.registry_id)
            ):
                raise RuntimeStorageUnavailable("authority registry identity differs")
            schema = row[0]["schema_version"]
            tables = {
                value["name"]
                for value in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                    " AND name IN ('runtime_handoff','runtime_source_sessions',"
                    "'runtime_handoff_stop','runtime_handoff_flat','runtime_handoff_commit',"
                    "'runtime_platform_returns')"
                )
            }
            if tables != set(
                (
                    "runtime_handoff",
                    "runtime_source_sessions",
                    "runtime_handoff_stop",
                    "runtime_handoff_flat",
                    "runtime_handoff_commit",
                    "runtime_platform_returns",
                )[: schema - 1]
            ):
                raise RuntimeStorageUnavailable("authority registry handoff schema differs")
            yield connection
            connection.commit()
        except sqlite3.Error as error:
            connection.rollback()
            raise RuntimeStorageUnavailable("authority database cannot be verified") from error
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _stores(
        self,
        bindings: RuntimeStorageBindings,
        identity_probe: Callable[[Path], RuntimeStoreIdentity] | None = None,
    ) -> str:
        if (
            bindings.state.store_id == bindings.journal.store_id
            or bindings.state.path.resolve() == bindings.journal.path.resolve()
        ):
            raise RuntimeStorageUnavailable("state and journal must be distinct registered stores")
        result = {}
        for role, store in (("state", bindings.state), ("journal", bindings.journal)):
            path = Path(store.path)
            if not path.is_file() or path.is_symlink():
                raise RuntimeStorageUnavailable("registered runtime storage is missing or unsafe")
            try:
                observed = (self._probe if identity_probe is None else identity_probe)(
                    path.resolve()
                )
            except (OSError, ValueError) as error:
                raise RuntimeStorageUnavailable("runtime store identity cannot be read") from error
            if (
                not isinstance(observed, RuntimeStoreIdentity)
                or observed.store_id != store.store_id
            ):
                raise RuntimeStorageUnavailable("runtime store identity differs")
            result[role] = {
                "path": str(path.resolve()),
                "store_id": str(store.store_id),
                "sequence": observed.sequence,
            }
        return json.dumps(result, sort_keys=True)

    @staticmethod
    def _require_continuity(observed: str, registered: str) -> None:
        current, previous = json.loads(observed), json.loads(registered)
        for role in ("state", "journal"):
            if (
                current[role]["path"] != previous[role]["path"]
                or current[role]["store_id"] != previous[role]["store_id"]
                or current[role]["sequence"] < previous[role]["sequence"]
            ):
                raise RuntimeStorageUnavailable("registered runtime storage continuity differs")

    @staticmethod
    def _snapshot(row: sqlite3.Row) -> RuntimeAuthoritySnapshot:
        return RuntimeAuthoritySnapshot(
            run_id=UUID(row["run_id"]),
            control_source=row["control_source"],
            authorization_epoch=row["authorization_epoch"],
            process_generation=row["process_generation"],
            owner_id=UUID(row["owner_id"]) if row["owner_id"] else None,
            phase=row["phase"],
        )

    def read(self, account: RuntimeAccountIdentity) -> RuntimeAuthoritySnapshot | None:
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM account_authority WHERE scope=?", (account.scope_digest,)
            ).fetchone()
            return self._snapshot(row) if row else None

    def _drain_for_registration(
        self, connection: sqlite3.Connection, scope: str, row: sqlite3.Row | None
    ) -> RuntimeHandoffRequest | None:
        pending = read_drain(connection, scope)
        if pending is not None and (
            row is None
            or pending.control_registry_id != self.registry_id
            or str(pending.source_run_id) != row["run_id"]
            or pending.source_control != row["control_source"]
            or pending.source_epoch != row["authorization_epoch"]
        ):
            raise RuntimeStorageUnavailable("handoff no longer names the original registration")
        return pending

    def read_handoff(self, account: RuntimeAccountIdentity) -> RuntimeHandoffRequest | None:
        scope = account.scope_digest
        with self._transaction(read_only=True) as connection:
            row = connection.execute(
                "SELECT * FROM account_authority WHERE scope=?", (scope,)
            ).fetchone()
            return self._drain_for_registration(connection, scope, row)

    def read_handoff_source_sessions(
        self, account: RuntimeAccountIdentity
    ) -> tuple[SourceSessionWitness, ...]:
        scope = account.scope_digest
        with self._transaction(read_only=True) as connection:
            request, row = self._retired_handoff(connection, scope)
            return read_source_sessions(connection, request, row)

    def _retired_handoff(
        self, connection: sqlite3.Connection, scope: str
    ) -> tuple[RuntimeHandoffRequest, sqlite3.Row]:
        row = connection.execute(
            "SELECT * FROM account_authority WHERE scope=?", (scope,)
        ).fetchone()
        request = self._drain_for_registration(connection, scope, row)
        if (
            request is None
            or row is None
            or row["phase"] != "retired"
            or row["owner_id"] is not None
        ):
            raise RuntimeAuthorityError("source must be retired before reading handoff evidence")
        return request, row

    def read_handoff_source(self, account: RuntimeAccountIdentity) -> HandoffSourceEvidence:
        with self._transaction(read_only=True) as connection:
            source, _ = self._handoff_source_evidence(connection, account.scope_digest)
            return source

    def _handoff_source_evidence(
        self, connection: sqlite3.Connection, scope: str
    ) -> tuple[HandoffSourceEvidence, sqlite3.Row]:
        request, row = self._retired_handoff(connection, scope)
        sessions = read_source_sessions(connection, request, row)
        stop = read_source_stop(connection, request, row, sessions)
        return HandoffSourceEvidence(request, stop, sessions, row["permit_digest"]), row

    def read_handoff_flat(self, account: RuntimeAccountIdentity) -> HandoffFlatWitness | None:
        with self._transaction(read_only=True) as connection:
            source, row = self._handoff_source_evidence(connection, account.scope_digest)
            return read_flat_witness(connection, source, row["process_generation"])

    def read_handoff_source_boundary(
        self, account: RuntimeAccountIdentity, expected: HandoffSourceEvidence
    ) -> bytes:
        before = self.observe(account)
        if before.lock_state != "free":
            raise RuntimeAuthorityError("handoff source lock must be free for export")
        with self._transaction(read_only=True) as connection:
            source, row = self._handoff_source_evidence(connection, account.scope_digest)
            if source != expected or self._snapshot(row) != before.registration:
                raise RuntimeFenceStale("handoff source changed during export")
            generation = row["process_generation"]
            witness = read_flat_witness(connection, source, generation)
            if witness is None:
                raise RuntimeAuthorityError("handoff has no recorded flat witness")
            boundary = export_source_boundary(account, source, generation, witness)
        if self.observe(account) != before:
            raise RuntimeFenceStale("handoff source changed during export")
        return boundary

    def _record_verified_flat_locked(
        self,
        account: RuntimeAccountIdentity,
        source: HandoffSourceEvidence,
        registration: RuntimeAuthoritySnapshot,
        witness: HandoffFlatWitness,
        *,
        lock_descriptor: int,
        maximum_age: int,
    ) -> HandoffFlatWitness:
        scope = account.scope_digest
        with self._transaction() as connection:
            current, row = self._handoff_source_evidence(connection, scope)
            if current != source or self._snapshot(row) != registration:
                raise RuntimeFenceStale("handoff source changed before flat confirmation")
            registered_lock = (row["lock_device"], row["lock_inode"])
            if self._lock_identity(scope, lock_descriptor) != registered_lock:
                raise RuntimeStorageUnavailable("handoff account lock was replaced")
            witness.require_source(source)
            recorded = persist_flat_witness(connection, source, row["process_generation"], witness)
            witness.require_fresh(now=time.time(), maximum_age=maximum_age)
            self._lock_identity(scope, lock_descriptor)
            return recorded

    def _handoff_commit_evidence(
        self,
        connection: sqlite3.Connection,
        account: RuntimeAccountIdentity,
        *,
        lock_descriptor: int | None = None,
    ) -> PreparedHandoffCommit:
        scope = account.scope_digest
        source, row = self._handoff_source_evidence(connection, scope)
        if lock_descriptor is not None and self._lock_identity(scope, lock_descriptor) != (
            row["lock_device"],
            row["lock_inode"],
        ):
            raise RuntimeStorageUnavailable("handoff account lock was replaced")
        generation = row["process_generation"]
        flat = read_flat_witness(connection, source, generation)
        if flat is None:
            raise RuntimeAuthorityError("handoff has no recorded flat witness")
        boundary = export_source_boundary(account, source, generation, flat)
        registration_digest = hashlib.sha256(json.dumps(tuple(row)).encode()).hexdigest()
        committed = read_handoff_commit(connection, scope)
        if committed is not None and (
            committed.request != source.request
            or committed.source_process_generation != generation
            or committed.source_registration_sha256 != registration_digest
            or committed.prepared.source_boundary_sha256 != hashlib.sha256(boundary).hexdigest()
        ):
            raise RuntimeStorageUnavailable("handoff ownership no longer names its frozen source")
        return PreparedHandoffCommit(
            source, self._snapshot(row), registration_digest, flat, boundary, committed
        )

    def read_handoff_commit(
        self,
        account: RuntimeAccountIdentity,
        *,
        expected_source: HandoffSourceEvidence | None = None,
    ) -> HandoffCommitReceipt | None:
        with self._transaction(read_only=True) as connection:
            if read_handoff_commit(connection, account.scope_digest) is None:
                return None
            current = self._handoff_commit_evidence(connection, account)
            if expected_source is not None and expected_source != current.source:
                raise RuntimeFenceStale(
                    "handoff source changed before reading its committed receipt"
                )
            return current.committed

    def _prepare_handoff_commit_locked(
        self, account: RuntimeAccountIdentity, lock_descriptor: int
    ) -> PreparedHandoffCommit:
        with self._transaction(read_only=True) as connection:
            return self._handoff_commit_evidence(
                connection, account, lock_descriptor=lock_descriptor
            )

    def _commit_handoff_locked(
        self,
        account: RuntimeAccountIdentity,
        checkpoint: PreparedHandoffCommit,
        prepared: HandoffPreparedIdentity,
        witness: HandoffFlatWitness,
        *,
        lock_descriptor: int,
        maximum_age: int,
    ) -> HandoffCommitReceipt:
        scope = account.scope_digest
        with self._transaction() as connection:
            current = self._handoff_commit_evidence(
                connection, account, lock_descriptor=lock_descriptor
            )
            if current != checkpoint:
                raise RuntimeFenceStale("handoff source changed before ownership commit")
            if current.committed is not None:
                if current.committed.prepared != prepared:
                    raise RuntimeHandoffConflict("handoff is committed to another prepared receipt")
                return current.committed
            if prepared.source_boundary_sha256 != hashlib.sha256(current.boundary).hexdigest():
                raise RuntimeHandoffConflict("prepared handoff does not bind the original source")
            witness.require_source(current.source)
            witness.require_not_behind(current.recorded_flat)
            now = time.time()
            witness.require_fresh(now=now, maximum_age=maximum_age)
            prepared.require_current(now)
            request = current.source.request
            receipt = HandoffCommitReceipt(
                request=request,
                source_process_generation=current.registration.process_generation,
                source_registration_sha256=current.source_registration_sha256,
                target_authorization_epoch=request.source_epoch + 1,
                prepared=prepared,
                flat=witness,
                committed_at_unix=int(now),
            )
            persist_handoff_commit(connection, receipt)
            self._lock_identity(scope, lock_descriptor)
            now = time.time()
            witness.require_fresh(now=now, maximum_age=maximum_age)
            prepared.require_current(now)
            return receipt

    def read_platform_return(
        self, account: RuntimeAccountIdentity, return_transfer_id: UUID
    ) -> PlatformReturnCommitReceipt | None:
        with self._transaction(read_only=True) as connection:
            return read_platform_return(
                connection, account.scope_digest, transfer_id=return_transfer_id
            )

    def _commit_platform_return_locked(
        self,
        account: RuntimeAccountIdentity,
        checkpoint: PreparedHandoffCommit,
        receipt: PlatformReturnCommitReceipt,
        *,
        lock_descriptor: int,
        revalidate: Callable[[], None],
        maximum_age: int,
    ) -> PlatformReturnCommitReceipt:
        scope = account.scope_digest
        doc = receipt.authorization
        with self._transaction() as connection:
            current = self._handoff_commit_evidence(
                connection, account, lock_descriptor=lock_descriptor
            )
            original = current.committed
            if current != checkpoint or original is None:
                raise RuntimeFenceStale("platform ownership changed before return commit")
            if (
                doc.control_registry_id != self.registry_id
                or doc.account_scope != scope
                or doc.tenant_id != original.prepared.tenant_id
                or doc.runner_id != original.prepared.target_runner_id
                or doc.source.authorization_epoch != original.target_authorization_epoch
                or doc.source.deployment_instance_id != original.request.target_run_id
                or doc.source.handoff_commit_sha256
                != hashlib.sha256(original.canonical_payload().encode()).hexdigest()
                or doc.target.run_id
                in {original.request.source_run_id, original.request.target_run_id}
            ):
                raise RuntimeHandoffConflict("platform return does not name the held ownership")
            require_unused_transfer_id(connection, doc.return_transfer_id)
            active = connection.execute(
                "SELECT * FROM account_authority WHERE scope=?", (scope,)
            ).fetchone()
            if active is None:
                raise RuntimeStorageUnavailable("platform return source registration is missing")
            revalidate()
            receipt.flat.require_fresh(now=time.time(), maximum_age=maximum_age)
            archive_outbound_handoff(connection, active, receipt, original.request.transfer_id)
            updated = connection.execute(
                """
                UPDATE account_authority
                SET run_id=?, control_source='local', permit_digest=?, authorization_epoch=?,
                    phase='return_pending', stores='{}'
                WHERE scope=? AND run_id=? AND authorization_epoch=? AND process_generation=?
                  AND phase='retired' AND owner_id IS NULL AND lock_device=? AND lock_inode=?
                """,
                (
                    str(doc.target.run_id),
                    doc.target.permit_sha256,
                    doc.target.authorization_epoch,
                    scope,
                    str(current.registration.run_id),
                    current.registration.authorization_epoch,
                    current.registration.process_generation,
                    *self._lock_identity(scope, lock_descriptor),
                ),
            )
            if updated.rowcount != 1:
                raise RuntimeFenceStale(
                    "platform return could not replace the original registration"
                )
            revalidate()
            receipt.flat.require_fresh(now=time.time(), maximum_age=maximum_age)
            if self._lock_identity(scope, lock_descriptor) != (
                active["lock_device"],
                active["lock_inode"],
            ):
                raise RuntimeFenceStale("platform return account lock changed before commit")
            if not doc.issued_at_unix <= time.time() < doc.expires_at_unix:
                raise RuntimeFenceStale("platform return authorization expired before commit")
            return receipt

    def _require_handoff_claim_allowed(
        self, connection: sqlite3.Connection, scope: str, row: sqlite3.Row | None
    ) -> PlatformReturnCommitReceipt | None:
        if read_handoff_commit(connection, scope) is not None:
            raise RuntimeAuthorityError("committed platform handoff requires target admission")
        if self._drain_for_registration(connection, scope, row) is not None and (
            row is None or row["phase"] != "recovery_required"
        ):
            raise RuntimeAuthorityError("handoff draining prevents a replacement run")
        if row is None:
            return None
        returned = read_platform_return(connection, scope, epoch=row["authorization_epoch"])
        if row["phase"] == "return_pending" and (
            returned is None or row["stores"] != "{}" or row["owner_id"] is not None
        ):
            raise RuntimeStorageUnavailable("pending return registration is inconsistent")
        if returned is not None and (
            str(returned.authorization.target.run_id) != row["run_id"]
            or returned.authorization.target.permit_sha256 != row["permit_digest"]
            or row["control_source"] != "local"
            or returned.authorization.control_registry_id != self.registry_id
        ):
            raise RuntimeStorageUnavailable("returned local registration differs from its receipt")
        return returned

    def _registered_lock(
        self, scope: str
    ) -> tuple[RuntimeAuthoritySnapshot, tuple[str, str]] | None:
        with self._transaction(read_only=True) as connection:
            row = connection.execute(
                "SELECT * FROM account_authority WHERE scope=?", (scope,)
            ).fetchone()
            if row is None:
                return None
            return self._snapshot(row), (row["lock_device"], row["lock_inode"])

    def _observe_lock(
        self, scope: str, registered: tuple[str, str] | None
    ) -> Literal["held", "free", "absent"]:
        path = self.root / f"{scope}.lock"
        try:
            with _LOCK_DESCRIPTOR_GUARD:
                descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                _LOCK_DESCRIPTORS.add(descriptor)
        except FileNotFoundError as error:
            if registered is None:
                return "absent"
            raise RuntimeStorageUnavailable("registered account lock is unavailable") from error
        except OSError as error:
            raise RuntimeStorageUnavailable("account lock cannot be observed") from error
        try:
            actual = self._lock_identity(scope, descriptor)
            if registered is not None and actual != registered:
                raise RuntimeStorageUnavailable("registered account lock was replaced")
            lock_state: Literal["held", "free"] = "free"
            try:
                fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                lock_state = "held"
            self._lock_identity(scope, descriptor)
            return lock_state
        finally:
            _release_lock(descriptor)

    def observe(self, account: RuntimeAccountIdentity) -> RuntimeAuthorityObservation:
        """Sample local control without creating a lock file or acquiring execution."""
        scope = account.scope_digest
        before = self._registered_lock(scope)
        lock_state = self._observe_lock(scope, before[1] if before else None)
        if before != self._registered_lock(scope):
            raise RuntimeStorageUnavailable("account registration changed during status inspection")
        return RuntimeAuthorityObservation(before[0] if before else None, lock_state)

    def claim(
        self,
        account: RuntimeAccountIdentity,
        *,
        run_id: UUID,
        permit_digest: str,
        expected_authorization_epoch: int,
        stores: RuntimeStorageBindings,
        control_source: Literal["local", "platform"] = "local",
    ) -> RuntimeLease:
        with self.account_guard(account) as guard:
            checkpoint = guard.prepare_claim(
                run_id=run_id,
                permit_digest=permit_digest,
                expected_authorization_epoch=expected_authorization_epoch,
                control_source=control_source,
            )
            return guard.claim(checkpoint, stores=stores)

    @contextmanager
    def account_guard(self, account: RuntimeAccountIdentity, *, require_registered: bool = False):
        from custos.core.runtime_account_guard import RuntimeAccountGuard

        descriptor = self._acquire_account_lock(account, require_registered=require_registered)
        guard = RuntimeAccountGuard(self, account, descriptor, _release_lock)
        try:
            with guard.preparation():
                yield guard
        finally:
            guard.close()

    def _acquire_account_lock(
        self, account: RuntimeAccountIdentity, *, require_registered: bool
    ) -> int:
        if self._read_only:
            raise RuntimeAuthorityError("read-only registry cannot acquire account control")
        with self._transaction() as connection:
            registered = connection.execute(
                "SELECT lock_device,lock_inode FROM account_authority WHERE scope=?",
                (account.scope_digest,),
            ).fetchone()
        if registered is None and require_registered:
            raise RuntimeAuthorityError("account has no registered lock")
        lock_path = self.root / f"{account.scope_digest}.lock"
        flags = os.O_RDWR | os.O_NOFOLLOW
        if registered is None:
            flags |= os.O_CREAT
        try:
            with _LOCK_DESCRIPTOR_GUARD:
                descriptor = os.open(lock_path, flags, 0o600)
                _LOCK_DESCRIPTORS.add(descriptor)
        except OSError as error:
            raise RuntimeStorageUnavailable("registered account lock is unavailable") from error
        try:
            actual = self._lock_identity(account.scope_digest, descriptor)
            if registered is not None and actual != (
                registered["lock_device"],
                registered["lock_inode"],
            ):
                raise RuntimeStorageUnavailable("registered account lock was replaced")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeAccountOccupied("another process holds the venue account") from error
            return descriptor
        except BaseException:
            _release_lock(descriptor)
            raise

    def _lock_identity(self, scope: str, descriptor: int) -> tuple[str, str]:
        try:
            held = os.fstat(descriptor)
            named = (self.root / f"{scope}.lock").lstat()
        except OSError as error:
            raise RuntimeStorageUnavailable("account lock identity cannot be read") from error
        identity = (str(held.st_dev), str(held.st_ino))
        if (
            not stat.S_ISREG(held.st_mode)
            or not stat.S_ISREG(named.st_mode)
            or identity != (str(named.st_dev), str(named.st_ino))
        ):
            raise RuntimeStorageUnavailable("account lock path no longer names the held file")
        return identity

    @staticmethod
    def _admit_claim(
        row: sqlite3.Row | None,
        *,
        run_id: UUID,
        permit_digest: str,
        expected_authorization_epoch: int,
        control_source: Literal["local", "platform"],
    ) -> tuple[int, int]:
        if (
            not isinstance(run_id, UUID)
            or not isinstance(permit_digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", permit_digest)
            or type(expected_authorization_epoch) is not int
            or expected_authorization_epoch < 0
            or control_source not in {"local", "platform"}
        ):
            raise RuntimeAuthorityError("runtime ownership request is invalid")
        if row is None:
            if expected_authorization_epoch != 0:
                raise RuntimeFenceStale("initial authorization must expect epoch zero")
            return 1, 1
        if expected_authorization_epoch != row["authorization_epoch"]:
            raise RuntimeFenceStale("authorization epoch differs")
        if control_source != row["control_source"]:
            raise RuntimeAuthorityError("control-source change requires explicit handoff")
        if any(
            type(row[counter]) is not int or not 0 < row[counter] <= 2**63 - 1
            for counter in ("authorization_epoch", "process_generation")
        ):
            raise RuntimeAuthorityError("runtime ownership counters are invalid")
        authorization_epoch = row["authorization_epoch"]
        if row["phase"] == "retired":
            if str(run_id) == row["run_id"] or permit_digest == row["permit_digest"]:
                raise RuntimeAuthorityError("retired runtime requires a new run and permit")
            authorization_epoch += 1
        elif row["phase"] in {"recovery_required", "return_pending"}:
            if str(run_id) != row["run_id"] or permit_digest != row["permit_digest"]:
                raise RuntimeAuthorityError("runtime recovery authorization differs")
        else:
            raise RuntimeAuthorityError("runtime registration phase is invalid")
        generation = row["process_generation"] + 1
        if not (0 < authorization_epoch <= 2**63 - 1 and 0 < generation <= 2**63 - 1):
            raise RuntimeAuthorityError("runtime ownership counters are exhausted or invalid")
        return authorization_epoch, generation

    def _prepare_claim_locked(
        self,
        account: RuntimeAccountIdentity,
        *,
        run_id: UUID,
        permit_digest: str,
        expected_authorization_epoch: int,
        control_source: Literal["local", "platform"],
        lock_descriptor: int,
    ) -> PreparedRuntimeClaim:
        from custos.core.runtime_account_guard import PreparedRuntimeClaim, PreparedRuntimeStore

        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM account_authority WHERE scope=?", (account.scope_digest,)
            ).fetchone()
            returned = self._require_handoff_claim_allowed(connection, account.scope_digest, row)
            identity = self._lock_identity(account.scope_digest, lock_descriptor)
            epoch, _generation = self._admit_claim(
                row,
                run_id=run_id,
                permit_digest=permit_digest,
                expected_authorization_epoch=expected_authorization_epoch,
                control_source=control_source,
            )
            prepared = {}
            if row is not None:
                if identity != (row["lock_device"], row["lock_inode"]):
                    raise RuntimeStorageUnavailable("registered account lock was replaced")
            if row is not None and row["phase"] != "return_pending":
                try:
                    metadata = json.loads(row["stores"])
                    for role in ("state", "journal"):
                        store = metadata[role]
                        path = Path(store["path"])
                        store_id = UUID(store["store_id"])
                        floor = RuntimeStoreIdentity(store_id, store["sequence"])
                        if not path.is_absolute() or not path.is_file() or path.is_symlink():
                            raise RuntimeStorageUnavailable(
                                "registered runtime storage is missing or unsafe"
                            )
                        if path.resolve() != path:
                            raise RuntimeStorageUnavailable(
                                "registered runtime storage path differs"
                            )
                        if role == "state":
                            current = self._probe(path)
                            if (
                                not isinstance(current, RuntimeStoreIdentity)
                                or current.store_id != store_id
                                or current.sequence < floor.sequence
                            ):
                                raise RuntimeStorageUnavailable(
                                    "registered state continuity differs"
                                )
                            floor = current
                        prepared[role] = PreparedRuntimeStore(path, floor.store_id, floor.sequence)
                    if (
                        prepared["state"].path == prepared["journal"].path
                        or prepared["state"].store_id == prepared["journal"].store_id
                    ):
                        raise RuntimeStorageUnavailable("registered stores must be distinct")
                except (KeyError, TypeError, OSError, ValueError) as error:
                    raise RuntimeStorageUnavailable(
                        "registered runtime storage cannot be verified"
                    ) from error
            return PreparedRuntimeClaim(
                control_registry_id=self.registry_id,
                account_scope=account.scope_digest,
                state=prepared.get("state"),
                journal=prepared.get("journal"),
                authorization_epoch=epoch,
                run_id=run_id,
                permit_digest=permit_digest,
                expected_authorization_epoch=expected_authorization_epoch,
                control_source=control_source,
                registration=tuple(row) if row is not None else None,
                platform_return=returned,
            )

    def _claim_locked(
        self,
        account: RuntimeAccountIdentity,
        *,
        checkpoint: PreparedRuntimeClaim,
        stores: RuntimeStorageBindings,
        identity_probe: Callable[[Path], RuntimeStoreIdentity] | None,
        lock_descriptor: int,
    ) -> RuntimeLease:
        active_probe = self._probe if identity_probe is None else identity_probe
        metadata = self._stores(stores, active_probe)
        if checkpoint.state is not None:
            current = json.loads(metadata)
            for role, floor in (("state", checkpoint.state), ("journal", checkpoint.journal)):
                observed = current[role]
                if (
                    observed["path"] != str(floor.path)
                    or observed["store_id"] != str(floor.store_id)
                    or observed["sequence"] < floor.sequence
                ):
                    raise RuntimeStorageUnavailable("prepared runtime storage continuity differs")
        owner_id = uuid4()
        run_id, control_source = checkpoint.run_id, checkpoint.control_source
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM account_authority WHERE scope=?", (account.scope_digest,)
            ).fetchone()
            returned = self._require_handoff_claim_allowed(connection, account.scope_digest, row)
            if returned != checkpoint.platform_return:
                raise RuntimeFenceStale("platform return receipt changed after preparation")
            if (tuple(row) if row is not None else None) != checkpoint.registration:
                raise RuntimeFenceStale("runtime registration changed after preparation")
            lock_identity = self._lock_identity(account.scope_digest, lock_descriptor)
            if row is not None and lock_identity != (row["lock_device"], row["lock_inode"]):
                raise RuntimeStorageUnavailable("registered account lock was replaced")
            authorization_epoch, generation = self._admit_claim(
                row,
                run_id=run_id,
                permit_digest=checkpoint.permit_digest,
                expected_authorization_epoch=checkpoint.expected_authorization_epoch,
                control_source=control_source,
            )
            if row is not None and row["phase"] != "return_pending":
                self._require_continuity(metadata, row["stores"])
            elif returned is not None:
                require_fresh_return_stores(connection, returned, metadata)
            fence = RuntimeFence(
                account.scope_digest,
                run_id,
                control_source,
                authorization_epoch,
                generation,
                owner_id,
            )
            connection.execute(
                """
                INSERT INTO account_authority VALUES (?,?,?,?,?,?,?,'recovery_required',?,?,?)
                ON CONFLICT(scope) DO UPDATE SET
                    run_id=excluded.run_id,control_source=excluded.control_source,
                    permit_digest=excluded.permit_digest,
                    authorization_epoch=excluded.authorization_epoch,
                    process_generation=excluded.process_generation,owner_id=excluded.owner_id,
                    phase=excluded.phase,stores=excluded.stores,
                    lock_device=excluded.lock_device,lock_inode=excluded.lock_inode
                """,
                (
                    account.scope_digest,
                    str(run_id),
                    control_source,
                    checkpoint.permit_digest,
                    authorization_epoch,
                    generation,
                    str(owner_id),
                    metadata,
                    *lock_identity,
                ),
            )
        return RuntimeLease(
            self,
            fence,
            stores,
            lock_descriptor,
            active_probe,
            new_authorization=row is None or row["phase"] in {"retired", "return_pending"},
        )

    def _current(self, connection: sqlite3.Connection, fence: RuntimeFence) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM account_authority WHERE scope=?", (fence.account_scope,)
        ).fetchone()
        if row is None or self._snapshot(row) != RuntimeAuthoritySnapshot(
            fence.run_id,
            fence.control_source,
            fence.authorization_epoch,
            fence.process_generation,
            fence.owner_id,
            row["phase"],
        ):
            raise RuntimeFenceStale("runtime process fence is stale")
        return row


class RuntimeLease:
    """An internal process owner, not a permit, flat-account proof or ready receipt."""

    def __init__(
        self,
        registry: RuntimeAuthorityRegistry,
        fence: RuntimeFence,
        stores: RuntimeStorageBindings,
        lock_descriptor: int,
        identity_probe: Callable[[Path], RuntimeStoreIdentity],
        *,
        new_authorization: bool,
    ) -> None:
        self._registry = registry
        self.fence = fence
        self._stores = stores
        self._probe = identity_probe
        self._closed = False
        self._pid = os.getpid()
        self._lock_descriptor = lock_descriptor
        self._action_guard = threading.RLock()
        self._observed_journal_sequence: int | None = None
        self._new_authorization = new_authorization

    def __enter__(self) -> RuntimeLease:
        return self

    @property
    def state_store(self) -> BoundRuntimeStore:
        return self._stores.state

    @property
    def journal_store(self) -> BoundRuntimeStore:
        self._require_open()
        return self._stores.journal

    @property
    def observed_journal_sequence(self) -> int:
        self._require_open()
        if self._observed_journal_sequence is None:
            raise RuntimeStorageUnavailable(
                "journal continuity has not been observed by this lease"
            )
        return self._observed_journal_sequence

    @property
    def control_registry_id(self) -> UUID:
        return self._registry.registry_id

    @property
    def permit_digest(self) -> str:
        self._require_open()
        with self._action_guard, self._registry._transaction() as connection:
            return str(self._assert_control(connection)["permit_digest"])

    def __exit__(self, *_exc) -> None:
        self.close()

    def _require_open(self) -> None:
        if self._closed or os.getpid() != self._pid:
            raise RuntimeFenceStale("runtime lease is closed or belongs to another process")

    def assert_current(self) -> None:
        self._require_open()
        with self._registry._transaction() as connection:
            row = self._assert_control(connection)
            observed = self._registry._stores(self._stores, self._probe)
            self._registry._require_continuity(observed, row["stores"])
            connection.execute(
                "UPDATE account_authority SET stores=? WHERE scope=?",
                (observed, self.fence.account_scope),
            )
            current_sequence = json.loads(observed)["journal"]["sequence"]
            self._observed_journal_sequence = max(
                self._observed_journal_sequence or 0, current_sequence
            )

    def assert_control_current(self) -> None:
        self._require_open()
        with self._registry._transaction() as connection:
            self._assert_control(connection)

    def record_source_session(self, witness: SourceSessionWitness) -> None:
        """Record the first source selection of this process under held Native continuity."""
        self._require_open()
        if (
            type(witness) is not SourceSessionWitness
            or witness.journal_id != self.journal_store.store_id
        ):
            raise RuntimeAuthorityError("source session does not name the held journal")
        with self._action_guard:
            self.assert_current()
            if witness.checkpoint_revision > self.observed_journal_sequence:
                raise RuntimeAuthorityError(
                    "source session is ahead of the observed journal revision"
                )
            with self._registry._transaction() as connection:
                self._assert_control(connection)
                persist_source_session(
                    connection, self.fence, witness, new_authorization=self._new_authorization
                )

    def begin_handoff_drain(
        self, request: RuntimeHandoffRequest, *, freeze: Callable[[], None]
    ) -> RuntimeHandoffRequest:
        """Freeze the current source before recording the durable drain interlock."""
        self._require_open()
        if type(request) is not RuntimeHandoffRequest:
            raise RuntimeFenceStale("handoff requires a typed request")
        request.require_source(self.control_registry_id, self.fence)
        with self._action_guard:
            self.assert_current()
            with self._registry._transaction() as connection:
                row = self._assert_control(connection)
                pending = self._registry._drain_for_registration(
                    connection, self.fence.account_scope, row
                )
                if pending is not None and pending != request:
                    raise RuntimeHandoffConflict("handoff conflicts with recorded request")
                if pending is None:
                    require_unused_transfer_id(connection, request.transfer_id)
                freeze()
                if pending is None:
                    persist_drain(connection, request)
        return request

    def pending_handoff(self) -> RuntimeHandoffRequest | None:
        self._require_open()
        with self._action_guard, self._registry._transaction(read_only=True) as connection:
            row = self._assert_control(connection)
            return self._registry._drain_for_registration(connection, self.fence.account_scope, row)

    def assert_increase_allowed(self) -> None:
        if self.pending_handoff() is not None:
            raise RuntimeAuthorityError("handoff draining prevents risk increase")

    @contextmanager
    def control_action(self):
        # Reject fork copies before touching a lock another parent thread may hold.
        self._require_open()
        with self._action_guard:
            self.assert_control_current()
            yield

    def _assert_control(self, connection: sqlite3.Connection) -> sqlite3.Row:
        row = self._registry._current(connection, self.fence)
        identity = self._registry._lock_identity(self.fence.account_scope, self._lock_descriptor)
        if identity != (row["lock_device"], row["lock_inode"]):
            raise RuntimeStorageUnavailable("registered account lock identity differs")
        if row["phase"] == "retired":
            raise RuntimeFenceStale("runtime has been retired")
        return row

    def retire(self, *, handoff_stop: SourceStopWitness | None = None) -> None:
        self._require_open()
        with self._action_guard:
            self.assert_current()
            with self._registry._transaction() as connection:
                row = self._assert_control(connection)
                if handoff_stop is not None:
                    request = self._registry._drain_for_registration(
                        connection, self.fence.account_scope, row
                    )
                    if request is None:
                        raise RuntimeAuthorityError("source stop requires a pending handoff")
                    checkpoint = handoff_stop.checkpoint
                    if (
                        checkpoint.journal_id != self.journal_store.store_id
                        or checkpoint.checkpoint_revision > self.observed_journal_sequence
                    ):
                        raise RuntimeAuthorityError("source stop differs from the held journal")
                    persist_source_stop(connection, request, row, handoff_stop)
                connection.execute(
                    "UPDATE account_authority SET phase='retired' WHERE scope=?",
                    (self.fence.account_scope,),
                )

    def close(self) -> None:
        if os.getpid() != self._pid:
            raise RuntimeFenceStale("runtime lease belongs to another process")
        with self._action_guard:
            if self._closed:
                return
            self._require_open()
            try:
                with self._registry._transaction() as connection:
                    self._registry._current(connection, self.fence)
                    connection.execute(
                        "UPDATE account_authority SET owner_id=NULL WHERE scope=?",
                        (self.fence.account_scope,),
                    )
            finally:
                self._closed = True
                _release_lock(self._lock_descriptor, unlock=True)
