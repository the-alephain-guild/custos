"""Persistent, closed platform account ownership on a registered local filesystem."""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
import os
import sqlite3
import stat
import sys
import threading
import time
import tomllib
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

try:
    import fcntl
except ImportError:
    fcntl = None

from custos.core.platform_papertrade_stop import PlatformPapertradeStopWitness
from custos.core.platform_process_identity import (
    PlatformAccountAliases,
    PlatformAuthorityBinding,
    PlatformFenceError,
    PlatformProcessSnapshot,
    canonical_platform_bytes,
    papertrade_opening_account,
    signed_account_aliases,
)
from custos.core.runtime_authority import RuntimeAccountOccupied, RuntimeAuthorityError

if TYPE_CHECKING:
    from custos.core.local_runtime_state import RuntimeAuthorityRegistry, RuntimeStoreIdentity
    from custos.core.platform_process_identity import PlatformProcessContext
    from custos.core.runner_command_intake import VerifiedRunnerCommand
    from custos.core.runner_fact import RunnerStateStore
    from custos.core.runtime_account_guard import HandoffAccountLease
    from custos.core.runtime_handoff import SourceStopWitness
    from custos.core.runtime_handoff_commit import HandoffCommitReceipt

_DESCRIPTORS: set[int] = set()
_DESCRIPTOR_GUARD = threading.RLock()
_MAX_EPOCH = 2**63 - 1
_REGISTRY_SCHEMA_VERSION = 5
_REGISTRY_DDL = """
CREATE TABLE platform_registry_meta(registry_id TEXT NOT NULL,host_scope_id TEXT NOT NULL,schema_version INTEGER NOT NULL);
CREATE TABLE platform_registry_files(name TEXT PRIMARY KEY,device INTEGER NOT NULL,inode INTEGER NOT NULL);
CREATE TABLE platform_store_bindings(store_id TEXT PRIMARY KEY,path TEXT NOT NULL UNIQUE,
 device INTEGER NOT NULL,inode INTEGER NOT NULL,mutation_seq INTEGER NOT NULL);
CREATE TABLE platform_process_claims(owner_id TEXT PRIMARY KEY,store_id TEXT NOT NULL,
 process_epoch INTEGER NOT NULL,aliases BLOB NOT NULL,context BLOB NOT NULL,
 adapter_binding BLOB NOT NULL,phase TEXT NOT NULL CHECK(phase IN ('claim_pending','claimed_closed','recovery_required','retired')),
 reason TEXT);
CREATE TABLE platform_alias_heads(digest TEXT PRIMARY KEY,alias BLOB NOT NULL,owner_id TEXT NOT NULL,
 process_epoch INTEGER NOT NULL,device INTEGER NOT NULL,inode INTEGER NOT NULL);
"""
_JOURNAL_DDL = """
CREATE TABLE platform_papertrade_journals(
 instance_id TEXT PRIMARY KEY,store_id TEXT NOT NULL,context BLOB NOT NULL,session_address TEXT NOT NULL,
 journal_id TEXT UNIQUE,device INTEGER,inode INTEGER,revision INTEGER,
 CHECK((journal_id IS NULL AND device IS NULL AND inode IS NULL AND revision IS NULL) OR
       (journal_id IS NOT NULL AND typeof(device)='integer' AND typeof(inode)='integer'
        AND typeof(revision)='integer' AND revision>0)));
"""
_STRATEGY_DDL = """
CREATE TABLE platform_papertrade_native_strategies(
 journal_id TEXT PRIMARY KEY NOT NULL REFERENCES platform_papertrade_journals(journal_id),
 strategy_id TEXT NOT NULL CHECK(typeof(strategy_id)='text' AND length(strategy_id)>0));
"""
_STOP_WITNESS_DDL = """
CREATE TABLE platform_papertrade_stop_witnesses(
 owner_id TEXT PRIMARY KEY NOT NULL REFERENCES platform_process_claims(owner_id),
 witness BLOB NOT NULL CHECK(typeof(witness)='blob'),
 witness_sha256 TEXT NOT NULL CHECK(length(witness_sha256)=64));
"""


_PROBE_DDL = """
CREATE TABLE platform_probe_holds(
 approval_id TEXT PRIMARY KEY NOT NULL,
 execution_id TEXT UNIQUE NOT NULL,
 binding_digest TEXT NOT NULL CHECK(length(binding_digest)=64),
 scope_alias TEXT NOT NULL CHECK(length(scope_alias)=64),
 account_alias TEXT NOT NULL CHECK(length(account_alias)=64),
 closed INTEGER NOT NULL DEFAULT 0 CHECK(closed IN (0,1)));
"""


def _registry_guards(version: int = _REGISTRY_SCHEMA_VERSION) -> dict[str, str]:
    guards = {}
    tables = (
        "platform_registry_meta",
        "platform_registry_files",
        "platform_store_bindings",
        "platform_process_claims",
        "platform_alias_heads",
    )
    if version >= 2:
        tables += ("platform_papertrade_journals",)
    if version >= 3:
        tables += ("platform_papertrade_native_strategies",)
    if version >= 4:
        tables += ("platform_papertrade_stop_witnesses",)
    if version >= 5:
        tables += ("platform_probe_holds",)
    for table in tables:
        name = table + "_no_delete"
        guards[name] = (
            f"CREATE TRIGGER {name} BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT,'platform history is retained'); END"
        )
        name = table + "_no_replace"
        key = {
            "platform_store_bindings": "store_id",
            "platform_process_claims": "owner_id",
            "platform_alias_heads": "digest",
            "platform_registry_files": "name",
            "platform_papertrade_journals": "instance_id",
            "platform_papertrade_native_strategies": "journal_id",
            "platform_papertrade_stop_witnesses": "owner_id",
            "platform_probe_holds": "approval_id",
        }.get(table)
        condition = "1" if key is None else f"{key}=NEW.{key}"
        if table == "platform_probe_holds":
            condition += (
                " OR execution_id=NEW.execution_id OR NEW.closed<>0 "
                "OR (closed=0 AND (scope_alias=NEW.scope_alias OR account_alias=NEW.account_alias))"
            )
        guards[name] = (
            f"CREATE TRIGGER {name} BEFORE INSERT ON {table} WHEN EXISTS(SELECT 1 FROM {table} WHERE {condition}) BEGIN SELECT RAISE(ABORT,'platform history is retained'); END"
        )
    updates = {
        "platform_registry_meta": "1",
        "platform_registry_files": "1",
        "platform_store_bindings": "NEW.store_id<>OLD.store_id OR NEW.path<>OLD.path OR NEW.device<>OLD.device OR NEW.inode<>OLD.inode OR typeof(NEW.mutation_seq)<>'integer' OR NEW.mutation_seq<OLD.mutation_seq",
        "platform_alias_heads": "NEW.digest<>OLD.digest OR NEW.alias<>OLD.alias OR NEW.device<>OLD.device OR NEW.inode<>OLD.inode OR typeof(NEW.process_epoch)<>'integer' OR NEW.process_epoch<=OLD.process_epoch",
        "platform_process_claims": "NEW.owner_id<>OLD.owner_id OR NEW.store_id<>OLD.store_id OR NEW.process_epoch<>OLD.process_epoch OR NEW.aliases<>OLD.aliases OR NEW.context<>OLD.context OR NEW.adapter_binding<>OLD.adapter_binding OR NOT ((OLD.phase='claim_pending' AND NEW.phase='claimed_closed' AND NEW.reason IS NULL) OR (OLD.phase IN ('claim_pending','claimed_closed') AND NEW.phase='recovery_required' AND NEW.reason='abandoned_claim') OR (OLD.phase='claimed_closed' AND NEW.phase='retired' AND NEW.reason IS NULL))",
    }
    if version >= 2:
        updates["platform_papertrade_journals"] = (
            "NEW.instance_id<>OLD.instance_id OR NEW.store_id<>OLD.store_id OR NEW.context<>OLD.context "
            "OR NEW.session_address<>OLD.session_address OR "
            "(OLD.journal_id IS NOT NULL AND (NEW.journal_id IS NOT OLD.journal_id "
            "OR NEW.device IS NOT OLD.device OR NEW.inode IS NOT OLD.inode "
            "OR typeof(NEW.revision)<>'integer' OR NEW.revision<OLD.revision))"
        )
    if version >= 3:
        updates["platform_papertrade_native_strategies"] = "1"
    if version >= 4:
        updates["platform_papertrade_stop_witnesses"] = "1"
    if version >= 5:
        updates["platform_probe_holds"] = (
            "NEW.approval_id<>OLD.approval_id OR NEW.execution_id<>OLD.execution_id "
            "OR NEW.binding_digest<>OLD.binding_digest OR NEW.scope_alias<>OLD.scope_alias "
            "OR NEW.account_alias<>OLD.account_alias OR OLD.closed<>0 OR NEW.closed<>1"
        )
    for table, condition in updates.items():
        name = table + "_guard_update"
        guards[name] = (
            f"CREATE TRIGGER {name} BEFORE UPDATE ON {table} WHEN {condition} BEGIN SELECT RAISE(ABORT,'platform history is immutable'); END"
        )
    return guards


def _validate_registry_schema(connection) -> int:
    versions = connection.execute("SELECT schema_version FROM platform_registry_meta").fetchall()
    if (
        len(versions) != 1
        or type(versions[0][0]) is not int
        or not 1 <= versions[0][0] <= _REGISTRY_SCHEMA_VERSION
    ):
        raise PlatformFenceError("platform_registry_schema_differs")
    version = versions[0][0]
    expected = {}
    schema = (
        _REGISTRY_DDL
        + (_JOURNAL_DDL if version >= 2 else "")
        + (_STRATEGY_DDL if version >= 3 else "")
        + (_STOP_WITNESS_DDL if version >= 4 else "")
        + (_PROBE_DDL if version >= 5 else "")
    )
    for statement in schema.split(";"):
        if statement.strip():
            expected[statement.split()[2].split("(")[0]] = " ".join(statement.split())
    expected.update(
        {name: " ".join(statement.split()) for name, statement in _registry_guards(version).items()}
    )
    actual = {
        row[0]: " ".join(row[1].split())
        for row in connection.execute(
            "SELECT name,sql FROM sqlite_master WHERE type IN ('table','trigger') AND name NOT LIKE 'sqlite_%'"
        )
    }
    if actual != expected:
        raise PlatformFenceError("platform_registry_schema_differs")
    return version


@dataclass(frozen=True)
class PlatformPapertradeJournal:
    path: Path
    session_address: str
    journal_id: UUID | None
    file_identity: tuple[int, int] | None
    minimum_revision: int
    native_strategy_id: str | None = None

    @property
    def native_open_args(self) -> dict[str, str | int]:
        if self.journal_id is None:
            return {"journal_mode": "initialize_new"}
        return {
            "journal_mode": "recover_existing",
            "expected_journal_id": str(self.journal_id),
            "minimum_journal_revision": self.minimum_revision,
        }


def _checked_native_strategy_id(value: str) -> str:
    if type(value) is not str or not value.strip() or not value.isascii() or "\0" in value:
        raise PlatformFenceError("platform_storage_identity_invalid")
    name, _, tag = value.rpartition("-")
    if value != "EXTERNAL" and not (name and tag):
        raise PlatformFenceError("platform_storage_identity_invalid")
    return value


def _fork_child() -> None:
    for descriptor in _DESCRIPTORS:
        os.close(descriptor)
    _DESCRIPTORS.clear()
    _DESCRIPTOR_GUARD.release()


_HAS_REQUIRED_OS_PRIMITIVES = fcntl is not None and all(
    hasattr(os, name) for name in ("register_at_fork", "O_NOFOLLOW", "O_CLOEXEC", "O_DIRECTORY")
)
if _HAS_REQUIRED_OS_PRIMITIVES:
    os.register_at_fork(
        before=_DESCRIPTOR_GUARD.acquire,
        after_in_parent=_DESCRIPTOR_GUARD.release,
        after_in_child=_fork_child,
    )


def _open(path, flags, *, dir_fd=None, mode=0o600):
    with _DESCRIPTOR_GUARD:
        descriptor = os.open(
            path, flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, mode, dir_fd=dir_fd
        )
        _DESCRIPTORS.add(descriptor)
        return descriptor


def _close(descriptor: int) -> None:
    with _DESCRIPTOR_GUARD:
        os.close(descriptor)
        _DESCRIPTORS.discard(descriptor)


def _identity(value) -> tuple[int, int]:
    return value.st_dev, value.st_ino


def _papertrade_journal_file(path: Path) -> tuple[int, int]:
    _require_private(path, directory=False)
    value = path.lstat()
    if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
        raise PlatformFenceError("platform_registry_storage_unsafe")
    return _identity(value)


def _require_private(path: Path, *, directory: bool) -> None:
    _require_parent_chain(path)
    try:
        value = path.lstat()
    except OSError as error:
        raise PlatformFenceError("platform_registry_storage_unavailable") from error
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(value.st_mode) or value.st_uid != os.geteuid() or value.st_mode & 0o077:
        raise PlatformFenceError("platform_registry_storage_unsafe")


def _require_parent_chain(path: Path) -> None:
    if not path.is_absolute() or ".." in path.parts:
        raise PlatformFenceError("platform_registry_storage_unsafe")
    for parent in path.parents:
        value = parent.lstat()
        trusted_owner = value.st_uid in {0, os.geteuid()}
        sticky_root = value.st_uid == 0 and value.st_mode & stat.S_ISVTX
        if (
            not stat.S_ISDIR(value.st_mode)
            or not trusted_owner
            or (value.st_mode & 0o022 and not sticky_root)
        ):
            raise PlatformFenceError("platform_registry_storage_unsafe")


def _require_local_filesystem(path: Path) -> None:
    if not _HAS_REQUIRED_OS_PRIMITIVES:
        raise PlatformFenceError("unsupported_storage")
    if sys.platform == "darwin":
        # Darwin's statfs64 prefix is fixed by sys/mount.h; the tail contains mount names.
        class StatFS(ctypes.Structure):
            _fields_ = [
                ("bsize", ctypes.c_uint32),
                ("iosize", ctypes.c_int32),
                ("counts", ctypes.c_uint64 * 5),
                ("fsid", ctypes.c_int32 * 2),
                ("owner", ctypes.c_uint32),
                ("type", ctypes.c_uint32),
                ("flags", ctypes.c_uint32),
                ("subtype", ctypes.c_uint32),
                ("name", ctypes.c_char * 16),
                ("tail", ctypes.c_byte * 2080),
            ]

        function = ctypes.CDLL(None, use_errno=True).statfs64
        function.argtypes = [ctypes.c_char_p, ctypes.POINTER(StatFS)]
        function.restype = ctypes.c_int
        result = StatFS()
        if function(os.fsencode(path), ctypes.byref(result)) != 0:
            raise PlatformFenceError("unsupported_storage")
        supported = result.flags & 0x1000 and result.name in {b"apfs", b"hfs"}
    elif sys.platform == "linux":
        matches = []
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            left, right = line.split(" - ", 1)
            mount = left.split()[4]
            for encoded, plain in (("\\040", " "), ("\\011", "\t"), ("\\134", "\\")):
                mount = mount.replace(encoded, plain)
            if path.is_relative_to(mount):
                matches.append((len(mount), right.split()[0]))
        supported = bool(matches) and max(matches)[1] in {
            "ext2",
            "ext3",
            "ext4",
            "xfs",
            "btrfs",
            "tmpfs",
            "overlay",
            "zfs",
        }
    else:
        supported = False
    if not supported:
        raise PlatformFenceError("unsupported_storage")


class PlatformProcessRegistry:
    """A machine-bound registry; holding a lease never authorizes an order."""

    @property
    def binding(self) -> PlatformAuthorityBinding:
        return self._binding

    @classmethod
    def initialize(cls, root: Path, *, host_scope_id: UUID):
        root = root.absolute()
        _require_parent_chain(root)
        if root.exists():
            _require_private(root, directory=True)
            if any(root.iterdir()):
                raise PlatformFenceError("platform_registry_already_exists")
        else:
            root.mkdir(mode=0o700)
        _require_local_filesystem(root)
        registry_id = uuid4()
        binding = PlatformAuthorityBinding(root, registry_id, host_scope_id)
        (root / "locks").mkdir(mode=0o700)
        descriptor = _open(root / "registry.sqlite3", os.O_CREAT | os.O_EXCL | os.O_RDWR)
        database_identity = _identity(os.fstat(descriptor))
        os.fsync(descriptor)
        _close(descriptor)
        connection = sqlite3.connect(root / "registry.sqlite3")
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=FULL")
            connection.executescript(
                _REGISTRY_DDL + _JOURNAL_DDL + _STRATEGY_DDL + _STOP_WITNESS_DDL + _PROBE_DDL
            )
            for statement in _registry_guards().values():
                connection.execute(statement)
            connection.execute(
                "INSERT INTO platform_registry_meta VALUES(?,?,?)",
                (str(registry_id), str(host_scope_id), _REGISTRY_SCHEMA_VERSION),
            )
            connection.commit()
        finally:
            connection.close()
        marker = canonical_platform_bytes(
            {
                "registry_id": str(registry_id),
                "host_scope_id": str(host_scope_id),
                "schema_version": 1,
                "root": _identity(root.stat()),
                "locks": _identity((root / "locks").stat()),
                "database": database_identity,
            }
        )
        descriptor = _open(root / "registry.identity", os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        try:
            with os.fdopen(os.dup(descriptor), "wb") as stream:
                stream.write(marker)
                stream.flush()
                os.fsync(stream.fileno())
            marker_identity = _identity(os.fstat(descriptor))
        finally:
            _close(descriptor)
        with sqlite3.connect(root / "registry.sqlite3") as connection:
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute(
                "INSERT INTO platform_registry_files VALUES('registry.identity',?,?)",
                marker_identity,
            )
        descriptor = _open(root, os.O_RDONLY | os.O_DIRECTORY)
        os.fsync(descriptor)
        _close(descriptor)
        return cls.open_registered(binding)

    @classmethod
    def open_machine_authority(cls, *, read_only: bool = False) -> PlatformProcessRegistry | None:
        """Open the registry installed by the host administrator."""
        if os.name != "posix":
            return None
        etc = Path("/private/etc" if sys.platform == "darwin" else "/etc")
        return cls._open_machine_authority(
            etc / "custos" / "platform-authority.toml", 0, read_only=read_only
        )

    @classmethod
    def _open_machine_authority(
        cls, path: Path, administrator_uid: int, *, read_only: bool = False
    ) -> PlatformProcessRegistry | None:
        try:
            named = path.lstat()
        except FileNotFoundError:
            return None
        except OSError as error:
            raise PlatformFenceError("platform_registry_storage_unavailable") from error

        if (
            not stat.S_ISREG(named.st_mode)
            or named.st_uid != administrator_uid
            or named.st_mode & 0o022
        ):
            raise PlatformFenceError("platform_registry_storage_unsafe")
        try:
            _require_parent_chain(path)
            descriptor = _open(path, os.O_RDONLY)
        except OSError as error:
            raise PlatformFenceError("platform_registry_storage_unavailable") from error
        try:
            opened = os.fstat(descriptor)
            if (
                not stat.S_ISREG(opened.st_mode)
                or opened.st_uid != administrator_uid
                or opened.st_mode & 0o022
                or _identity(path.lstat()) != _identity(opened)
            ):
                raise PlatformFenceError("platform_registry_storage_unsafe")
            content = os.pread(descriptor, 4097, 0)
        except OSError as error:
            raise PlatformFenceError("platform_registry_storage_unavailable") from error
        finally:
            _close(descriptor)
        try:
            if len(content) > 4096:
                raise ValueError("platform authority configuration exceeds its size bound")
            document = tomllib.loads(content.decode())
            if document.keys() != {
                "schema_version",
                "authority_root",
                "registry_id",
                "host_scope_id",
            }:
                raise ValueError("platform authority configuration fields differ")
            root = Path(document["authority_root"])
            registry_id = UUID(document["registry_id"])
            host_scope_id = UUID(document["host_scope_id"])
            if (
                str(root) != document["authority_root"]
                or root.anchor != "/"
                or str(registry_id) != document["registry_id"]
                or str(host_scope_id) != document["host_scope_id"]
            ):
                raise ValueError("platform authority configuration is not canonical")
            binding = PlatformAuthorityBinding(
                root, registry_id, host_scope_id, document["schema_version"]
            )
        except (UnicodeError, ValueError, TypeError, AttributeError) as error:
            raise PlatformFenceError("platform_registry_binding_invalid") from error
        return cls.open_registered(binding, read_only=read_only)

    @classmethod
    def open_registered(cls, binding: PlatformAuthorityBinding, *, read_only: bool = False):
        if not isinstance(binding, PlatformAuthorityBinding):
            raise PlatformFenceError("platform_registry_binding_invalid")
        registry = cls.__new__(cls)
        registry._binding = binding
        registry._read_only = read_only
        registry._pid = os.getpid()
        registry._mutex = threading.RLock()
        registry._leases = {}
        registry._fds = {}
        try:
            _require_local_filesystem(binding.authority_root)
            for name, directory in (
                (".", True),
                ("locks", True),
                ("registry.identity", False),
                ("registry.sqlite3", False),
            ):
                path = binding.authority_root / name
                _require_private(path, directory=directory)
                registry._fds[name] = _open(
                    path, os.O_RDONLY | (os.O_DIRECTORY if directory else 0)
                )
            descriptor = registry._fds["registry.identity"]
            marker_bytes = os.pread(descriptor, 4097, 0)
            marker = json.loads(marker_bytes)
            if (
                len(marker_bytes) > 4096
                or canonical_platform_bytes(marker) != marker_bytes
                or marker.get("registry_id") != str(binding.registry_id)
                or marker.get("host_scope_id") != str(binding.host_scope_id)
                or marker.get("schema_version") != 1
            ):
                raise PlatformFenceError("platform_registry_binding_invalid")
            registry._marker_bytes = marker_bytes
            registry._marker = marker
            registry._require_current()
            with registry._transaction(write=False) as connection:
                rows = connection.execute("SELECT * FROM platform_registry_meta").fetchall()
                if len(rows) != 1 or tuple(rows[0])[:2] != (
                    str(binding.registry_id),
                    str(binding.host_scope_id),
                ):
                    raise PlatformFenceError("platform_registry_binding_invalid")
                marker_identity = connection.execute(
                    "SELECT device,inode FROM platform_registry_files WHERE name='registry.identity'"
                ).fetchone()
                if marker_identity is None or tuple(marker_identity) != _identity(
                    os.fstat(descriptor)
                ):
                    raise PlatformFenceError("platform_registry_replaced")
                version = rows[0]["schema_version"]
            if version < _REGISTRY_SCHEMA_VERSION:
                if read_only:
                    raise PlatformFenceError("platform_registry_schema_differs")
                registry._upgrade_schema()
            return registry
        except BaseException as error:
            for descriptor in registry._fds.values():
                _close(descriptor)
            if isinstance(error, (OSError, ValueError, TypeError, KeyError)):
                raise PlatformFenceError("platform_registry_storage_unavailable") from error
            raise

    def _require_current(self) -> None:
        if os.getpid() != self._pid or not self._fds:
            raise PlatformFenceError("platform_registry_process_stale")
        root = self.binding.authority_root
        for name, directory in (
            (".", True),
            ("locks", True),
            ("registry.identity", False),
            ("registry.sqlite3", False),
        ):
            path = root / name
            _require_private(path, directory=directory)
            if _identity(path.lstat()) != _identity(os.fstat(self._fds[name])):
                raise PlatformFenceError("platform_registry_replaced")
        if os.pread(self._fds["registry.identity"], 4097, 0) != self._marker_bytes:
            raise PlatformFenceError("platform_registry_replaced")
        for name, key in ((".", "root"), ("locks", "locks"), ("registry.sqlite3", "database")):
            if tuple(self._marker[key]) != _identity(os.fstat(self._fds[name])):
                raise PlatformFenceError("platform_registry_replaced")

    @contextmanager
    def _transaction(self, *, write=True):
        self._require_current()
        if write and self._read_only:
            raise PlatformFenceError("platform_registry_unavailable")
        from custos.core.offline_sqlite import store_uri

        connection = sqlite3.connect(
            store_uri(self.binding.authority_root / "registry.sqlite3", read_only=self._read_only),
            uri=True,
            timeout=5,
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute(
                "PRAGMA query_only=ON" if self._read_only else "PRAGMA synchronous=FULL"
            )
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            _validate_registry_schema(connection)
            yield connection
            if write:
                connection.commit()
            self._require_current()
        except sqlite3.Error as error:
            raise PlatformFenceError("platform_registry_unavailable") from error
        finally:
            connection.close()

    def _upgrade_schema(self) -> None:
        with self._transaction() as connection:
            version = _validate_registry_schema(connection)
            if version == _REGISTRY_SCHEMA_VERSION:
                return
            if version < 2:
                connection.execute(_JOURNAL_DDL)
            if version < 3:
                connection.execute(_STRATEGY_DDL)
            if version < 4:
                connection.execute(_STOP_WITNESS_DDL)
            if version < 5:
                connection.execute(_PROBE_DDL)
            present_guards = _registry_guards(version)
            for name, statement in _registry_guards().items():
                if name not in present_guards:
                    connection.execute(statement)
            # The marker describes the host identity format, which is unchanged.
            # Only this transaction changes the guarded database schema version.
            connection.execute("DROP TRIGGER platform_registry_meta_guard_update")
            connection.execute(
                "UPDATE platform_registry_meta SET schema_version=?",
                (_REGISTRY_SCHEMA_VERSION,),
            )
            connection.execute(_registry_guards()["platform_registry_meta_guard_update"])
            _validate_registry_schema(connection)

    def read_papertrade_stop_witness(self, owner_id: UUID) -> PlatformPapertradeStopWitness | None:
        """Read immutable stop evidence for a process retired by this registry."""
        with self._transaction(write=False) as connection:
            return self._read_papertrade_stop_witness(connection, owner_id)

    @staticmethod
    def _read_papertrade_stop_witness(
        connection: sqlite3.Connection, owner_id: UUID
    ) -> PlatformPapertradeStopWitness | None:
        row = connection.execute(
            "SELECT stop.witness,stop.witness_sha256,claim.phase,claim.process_epoch,claim.store_id "
            "FROM platform_papertrade_stop_witnesses stop JOIN platform_process_claims claim USING(owner_id) "
            "WHERE stop.owner_id=?",
            (str(owner_id),),
        ).fetchone()
        if row is None:
            return None
        witness = PlatformPapertradeStopWitness.from_retained(row["witness"], row["witness_sha256"])
        if (
            row["phase"] != "retired"
            or witness.owner_id != owner_id
            or witness.process_epoch != row["process_epoch"]
            or str(witness.store_id) != row["store_id"]
        ):
            raise PlatformFenceError("platform_storage_binding_differs")
        return witness

    def open_papertrade_return_reader(
        self, instance: UUID, *, tenant_id: str, runner_id: UUID
    ) -> RunnerStateStore:
        """Select the exact registered outbox without opening a database writer."""
        from custos.core.runner_fact import RunnerFactOutbox, RunnerStateStore

        with self._transaction(write=False) as connection:
            binding = connection.execute(
                """
                SELECT store.* FROM platform_papertrade_journals AS journal
                JOIN platform_store_bindings AS store USING(store_id)
                WHERE journal.instance_id=? AND journal.journal_id IS NOT NULL
                """,
                (str(instance),),
            ).fetchone()
            if binding is None:
                raise PlatformFenceError("platform_storage_unregistered")
            path = Path(binding["path"])
            try:
                if _identity(path.lstat()) != (binding["device"], binding["inode"]):
                    raise PlatformFenceError("platform_storage_replaced")
                outbox = RunnerFactOutbox(path, read_only=True)
            except OSError as error:
                raise PlatformFenceError("platform_storage_unavailable") from error
            self._check_storage(binding, outbox.platform_storage_snapshot())
        return RunnerStateStore(
            outbox=outbox,
            identity=None,
            tenant_id=tenant_id,
            runner_id=runner_id,
            authority_resolver=None,
        )

    def _verify_papertrade_return_source(
        self,
        store,
        context: PlatformProcessContext,
        stop: VerifiedRunnerCommand,
        commit: HandoffCommitReceipt,
    ) -> PlatformPapertradeStopWitness:
        self._require_store(store)
        snapshot = store.papertrade_applied_stop_snapshot(context, stop)
        owner_id = snapshot.current_owner_id
        if owner_id is None:
            raise PlatformFenceError("platform_stop_evidence_unavailable")
        aliases = signed_account_aliases(context)
        mirror = next((entry for entry in snapshot.mirrors if entry.owner_id == owner_id), None)
        if (
            mirror is None
            or mirror.context_bytes != context.binding_bytes
            or mirror.aliases_bytes
            != canonical_platform_bytes([asdict(alias) for alias in aliases])
            or mirror.adapter_binding
            != canonical_platform_bytes(asdict(papertrade_opening_account(context)))
        ):
            raise PlatformFenceError("platform_storage_binding_differs")
        with self._transaction(write=False) as connection:
            self._check_snapshot(connection, snapshot)
            witness = self._read_papertrade_stop_witness(connection, owner_id)
            if witness is None:
                raise PlatformFenceError("platform_stop_evidence_unavailable")
            if (
                witness.deployment_instance_id != context.authority.deployment_instance_id
                or witness.process_epoch != mirror.process_epoch
                or witness.store_id != snapshot.storage.store_id
                or witness.store_sequence > snapshot.storage.mutation_seq
                or witness.account_scope != commit.request.account_scope
                or witness.handoff_commit_sha256
                != hashlib.sha256(commit.canonical_payload().encode()).hexdigest()
                or witness.stop_fingerprint != stop.command_fingerprint
                or witness.stop_generation != stop.command.generation
            ):
                raise PlatformFenceError("platform_storage_binding_differs")
            self._require_retired_aliases(connection, aliases, witness)
            checkpoint = witness.flat.checkpoint
            journal = self._load_papertrade_journal(
                connection, context, witness.store_id, checkpoint.session_address
            )
            if (
                journal.journal_id != checkpoint.journal_id
                or journal.minimum_revision < checkpoint.checkpoint_revision
            ):
                raise PlatformFenceError("platform_storage_binding_differs")
            return witness

    def _require_retired_aliases(self, connection, aliases, witness) -> None:
        for alias in aliases:
            name = alias.digest + ".lock"
            path = self.binding.authority_root / "locks" / name
            head = connection.execute(
                "SELECT * FROM platform_alias_heads WHERE digest=?", (alias.digest,)
            ).fetchone()
            if (
                head is None
                or head["owner_id"] != str(witness.owner_id)
                or head["process_epoch"] != witness.process_epoch
                or bytes(head["alias"]) != canonical_platform_bytes(asdict(alias))
            ):
                raise PlatformFenceError("platform_owner_stale")
            _require_private(path, directory=False)
            if _identity(path.lstat()) != (head["device"], head["inode"]):
                raise PlatformFenceError("platform_alias_lock_replaced")

    def prepare_papertrade_journal(
        self,
        store,
        context: PlatformProcessContext,
        handoff: HandoffAccountLease,
        session_address: str,
    ) -> PlatformPapertradeJournal:
        self._require_store(store)
        try:
            handoff.assert_current(context=context)
        except (OSError, sqlite3.Error, RuntimeAuthorityError) as error:
            raise PlatformFenceError("platform_handoff_account_unavailable") from error
        snapshot = store.platform_process_snapshot(context.authority)
        if snapshot.context != context or context.spec["connector"] != "papertrade":
            raise PlatformFenceError("platform_desired_stale")
        instance = str(context.authority.deployment_instance_id)
        with self._transaction() as connection:
            self._check_snapshot(connection, snapshot)
            saved = connection.execute(
                "SELECT * FROM platform_papertrade_journals WHERE instance_id=?", (instance,)
            ).fetchone()
            if saved is None:
                connection.execute(
                    "INSERT INTO platform_papertrade_journals (instance_id,store_id,context,session_address) VALUES(?,?,?,?)",
                    (
                        instance,
                        str(snapshot.storage.store_id),
                        context.binding_bytes,
                        session_address,
                    ),
                )
            return self._load_papertrade_journal(
                connection, context, snapshot.storage.store_id, session_address
            )

    def _load_papertrade_journal(
        self,
        connection,
        context,
        store_id: UUID,
        session_address: str,
        *,
        initializing: bool = False,
    ) -> PlatformPapertradeJournal:
        instance = str(context.authority.deployment_instance_id)
        path = self.binding.authority_root / f"papertrade-{instance}.redb"
        saved = connection.execute(
            """
            SELECT journal.*, native.strategy_id AS native_strategy_id
            FROM platform_papertrade_journals AS journal
            LEFT JOIN platform_papertrade_native_strategies AS native USING(journal_id)
            WHERE journal.instance_id=?
            """,
            (instance,),
        ).fetchone()
        if saved is None or (
            saved["store_id"],
            bytes(saved["context"]),
            saved["session_address"],
        ) != (str(store_id), context.binding_bytes, session_address):
            raise PlatformFenceError("platform_storage_binding_differs")
        if saved["journal_id"] is None:
            if not initializing:
                try:
                    path.lstat()
                except FileNotFoundError:
                    pass
                else:
                    raise PlatformFenceError("platform_storage_unregistered")
            return PlatformPapertradeJournal(path, session_address, None, None, 0)
        identity = (saved["device"], saved["inode"])
        if _papertrade_journal_file(path) != identity:
            raise PlatformFenceError("platform_storage_replaced")
        try:
            journal_id = UUID(saved["journal_id"])
        except ValueError as error:
            raise PlatformFenceError("platform_storage_identity_invalid") from error
        if str(journal_id) != saved["journal_id"] or journal_id.int == 0:
            raise PlatformFenceError("platform_storage_identity_invalid")
        strategy_id = saved["native_strategy_id"]
        if strategy_id is not None:
            strategy_id = _checked_native_strategy_id(strategy_id)
        return PlatformPapertradeJournal(
            path,
            session_address,
            journal_id,
            identity,
            saved["revision"],
            strategy_id,
        )

    def require_registered_store(self, store) -> None:
        """Check both identities before opening the writable command store."""
        self._require_store(store)
        snapshot = store.platform_storage_snapshot()
        with self._mutex, self._transaction(write=False) as connection:
            row = connection.execute(
                "SELECT * FROM platform_store_bindings WHERE store_id=? OR path=?",
                (str(snapshot.store_id), str(snapshot.path)),
            ).fetchone()
            if row is None:
                raise PlatformFenceError("platform_storage_unregistered")
            self._check_storage(row, snapshot)

    def require_retired_store(self, store) -> None:
        """A crashed, unresolved or running execution must not be reported offline."""
        self.require_registered_store(store)
        snapshot = store.platform_storage_snapshot()
        with self._mutex, self._transaction(write=False) as connection:
            if connection.execute(
                "SELECT 1 FROM platform_process_claims WHERE store_id=? AND phase<>'retired' LIMIT 1",
                (str(snapshot.store_id),),
            ).fetchone():
                raise PlatformFenceError("platform_account_occupied")

    def register_store(self, store) -> None:
        self._require_store(store)
        snapshot = store.platform_storage_snapshot()
        with self._mutex, self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM platform_store_bindings WHERE store_id=? OR path=?",
                (str(snapshot.store_id), str(snapshot.path)),
            ).fetchone()
            if row is not None:
                self._check_storage(row, snapshot)
            else:
                connection.execute(
                    "INSERT INTO platform_store_bindings VALUES(?,?,?,?,?)",
                    (
                        str(snapshot.store_id),
                        str(snapshot.path),
                        *snapshot.file_identity,
                        snapshot.mutation_seq,
                    ),
                )

    @staticmethod
    def _require_store(store):
        from custos.core.runner_fact import RunnerStateStore

        if not isinstance(store, RunnerStateStore):
            raise PlatformFenceError("platform_storage_identity_invalid")

    @staticmethod
    def _check_storage(row, snapshot) -> None:
        if (
            row["store_id"] != str(snapshot.store_id)
            or row["path"] != str(snapshot.path)
            or (row["device"], row["inode"]) != snapshot.file_identity
        ):
            raise PlatformFenceError("platform_storage_binding_differs")
        if type(row["mutation_seq"]) is not int or snapshot.mutation_seq < row["mutation_seq"]:
            raise PlatformFenceError("platform_storage_continuity_regressed")

    def _check_snapshot(self, connection, snapshot) -> None:
        row = connection.execute(
            "SELECT * FROM platform_store_bindings WHERE store_id=?",
            (str(snapshot.storage.store_id),),
        ).fetchone()
        if row is None:
            raise PlatformFenceError("platform_storage_unregistered")
        self._check_storage(row, snapshot.storage)
        for mirror in snapshot.mirrors:
            claim = connection.execute(
                "SELECT * FROM platform_process_claims WHERE owner_id=?", (str(mirror.owner_id),)
            ).fetchone()
            if (
                mirror.registry_id != self.binding.registry_id
                or claim is None
                or claim["store_id"] != str(snapshot.storage.store_id)
                or claim["process_epoch"] != mirror.process_epoch
                or bytes(claim["aliases"]) != mirror.aliases_bytes
                or bytes(claim["context"]) != mirror.context_bytes
                or bytes(claim["adapter_binding"]) != mirror.adapter_binding
            ):
                raise PlatformFenceError("platform_registry_continuity_regressed")
            for alias in json.loads(mirror.aliases_bytes):
                from custos.core.platform_process_identity import PlatformAccountAlias

                digest = PlatformAccountAlias(**alias).digest
                head = connection.execute(
                    "SELECT process_epoch FROM platform_alias_heads WHERE digest=?", (digest,)
                ).fetchone()
                if head is None or head[0] < mirror.process_epoch:
                    raise PlatformFenceError("platform_registry_continuity_regressed")

    @staticmethod
    def _require_no_open_probe(connection, aliases):
        for alias in aliases:
            if connection.execute(
                "SELECT 1 FROM platform_probe_holds WHERE closed=0 AND (scope_alias=? OR account_alias=?)",
                (alias.digest, alias.digest),
            ).fetchone():
                raise PlatformFenceError("platform_account_occupied")

    def _lock_aliases(self, aliases, *, probe=False):
        acquired = []
        try:
            for alias in aliases:
                with self._transaction(write=False) as connection:
                    head = connection.execute(
                        "SELECT * FROM platform_alias_heads WHERE digest=?", (alias.digest,)
                    ).fetchone()
                    if not probe:
                        self._require_no_open_probe(connection, (alias,))
                name = alias.digest + ".lock"
                flags = os.O_RDWR | (os.O_CREAT | os.O_EXCL if head is None else 0)
                try:
                    descriptor = _open(name, flags, dir_fd=self._fds["locks"])
                except FileExistsError:
                    descriptor = _open(name, os.O_RDWR, dir_fd=self._fds["locks"])
                acquired.append((alias, descriptor))
                value = os.fstat(descriptor)
                _require_private(self.binding.authority_root / "locks" / name, directory=False)
                if head is not None and _identity(value) != (head["device"], head["inode"]):
                    raise PlatformFenceError("platform_alias_lock_replaced")
                if _identity(value) != _identity(
                    os.stat(name, dir_fd=self._fds["locks"], follow_symlinks=False)
                ):
                    raise PlatformFenceError("platform_alias_lock_replaced")
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise PlatformFenceError("platform_account_occupied") from error
                os.fsync(descriptor)
            os.fsync(self._fds["locks"])
            return acquired
        except BaseException as error:
            for _, descriptor in reversed(acquired):
                _close(descriptor)
            if isinstance(error, OSError):
                raise PlatformFenceError("platform_alias_lock_unavailable") from error
            raise

    def claim_closed(
        self,
        store,
        account: PlatformAccountAliases,
        *,
        handoff_registry: RuntimeAuthorityRegistry | None = None,
        held_handoff: HandoffAccountLease | None = None,
    ) -> PlatformProcessLease:
        return self._claim_closed(
            store,
            account,
            handoff_registry=handoff_registry,
            held_handoff=held_handoff,
        )

    def claim_papertrade_stop_recovery(
        self,
        store,
        verified: VerifiedRunnerCommand,
        *,
        handoff_registry: RuntimeAuthorityRegistry,
        session_address: str,
    ) -> tuple[PlatformProcessLease, PlatformPapertradeJournal]:
        """Hold the original account and registered journal for the current STOP."""
        self._require_current()
        self._require_store(store)
        snapshot = store.papertrade_stop_recovery_snapshot(verified)
        if snapshot is None:
            raise PlatformFenceError("platform_desired_stale")
        context = snapshot.context
        account = PlatformAccountAliases._from_native_resolution(
            context,
            signed_account_aliases(context),
            canonical_platform_bytes(asdict(papertrade_opening_account(context))),
        )
        lease = self._claim_closed(
            store,
            account,
            handoff_registry=handoff_registry,
            recovery=(verified, session_address),
        )
        assert lease._papertrade_journal is not None
        return lease, lease._papertrade_journal

    def _recovery_journal(
        self, connection, snapshot, account, session_address: str
    ) -> PlatformPapertradeJournal:
        """Verify that recovery still names the last physical claim and file."""
        previous = next(
            (
                binding
                for binding in snapshot.mirrors
                if binding.owner_id == snapshot.current_owner_id
            ),
            None,
        )
        if (
            previous is None
            or previous.aliases_bytes != account.aliases_bytes
            or previous.context_bytes != account.context.binding_bytes
            or previous.adapter_binding != account.adapter_binding
        ):
            raise PlatformFenceError("platform_storage_binding_differs")
        heads = {
            tuple(
                connection.execute(
                    "SELECT owner_id, process_epoch FROM platform_alias_heads WHERE digest=?",
                    (alias.digest,),
                ).fetchone()
                or ()
            )
            for alias in account.aliases
        }
        if len(heads) != 1 or () in heads:
            raise PlatformFenceError("platform_owner_stale")
        ((owner, epoch),) = heads
        if (owner, epoch) != (str(previous.owner_id), previous.process_epoch):
            interrupted = connection.execute(
                "SELECT * FROM platform_process_claims WHERE owner_id=?", (owner,)
            ).fetchone()
            if (
                interrupted is None
                or interrupted["phase"] != "claim_pending"
                or epoch <= previous.process_epoch
                or epoch != interrupted["process_epoch"]
                or interrupted["store_id"] != str(snapshot.storage.store_id)
                or bytes(interrupted["context"]) != account.context.binding_bytes
                or bytes(interrupted["aliases"]) != account.aliases_bytes
                or bytes(interrupted["adapter_binding"]) != account.adapter_binding
            ):
                raise PlatformFenceError("platform_owner_stale")
        journal = self._load_papertrade_journal(
            connection, account.context, snapshot.storage.store_id, session_address
        )
        if journal.journal_id is None:
            raise PlatformFenceError("platform_storage_unregistered")
        return journal

    def _claim_closed(
        self,
        store,
        account: PlatformAccountAliases,
        *,
        handoff_registry: RuntimeAuthorityRegistry | None,
        held_handoff: HandoffAccountLease | None = None,
        recovery: tuple[VerifiedRunnerCommand, str] | None = None,
    ):
        self._require_current()
        self._require_store(store)
        if type(account) is not PlatformAccountAliases:
            raise PlatformFenceError("platform_account_identity_invalid")
        stop = recovery[0] if recovery is not None else None

        def current_snapshot():
            snapshot = (
                store.platform_process_snapshot(account.context.authority)
                if stop is None
                else store.papertrade_stop_recovery_snapshot(stop)
            )
            if snapshot is None or snapshot.context.binding_bytes != account.context.binding_bytes:
                raise PlatformFenceError("platform_desired_stale")
            return snapshot

        with self._mutex, ExitStack() as acquisition:
            handoff = None
            if account.context.spec["connector"] == "papertrade":
                from custos.core.local_runtime_state import RuntimeAuthorityRegistry
                from custos.core.runtime_account_guard import HandoffAccountLease

                if held_handoff is not None:
                    if (
                        type(held_handoff) is not HandoffAccountLease
                        or handoff_registry is not None
                    ):
                        raise PlatformFenceError("platform_handoff_account_unavailable")
                    handoff = held_handoff
                elif not isinstance(handoff_registry, RuntimeAuthorityRegistry):
                    raise PlatformFenceError("platform_handoff_account_unavailable")
                else:
                    try:
                        with handoff_registry.account_guard(
                            papertrade_opening_account(account.context), require_registered=True
                        ) as guard:
                            handoff = guard.claim_platform_handoff_opening(account.context)
                    except RuntimeAccountOccupied as error:
                        raise PlatformFenceError("platform_account_occupied") from error
                    except (OSError, sqlite3.Error, RuntimeAuthorityError) as error:
                        raise PlatformFenceError("platform_handoff_account_unavailable") from error
                    acquisition.callback(handoff.close)
                try:
                    handoff.bind_platform_process(account.context)
                except (OSError, sqlite3.Error, RuntimeAuthorityError) as error:
                    raise PlatformFenceError("platform_handoff_account_unavailable") from error
            elif handoff_registry is not None or held_handoff is not None:
                raise PlatformFenceError("platform_account_identity_invalid")
            locks = self._lock_aliases(account.aliases)
            try:
                snapshot = current_snapshot()
                owner = uuid4()
                recovery_journal = None
                with self._transaction() as connection:
                    self._check_snapshot(connection, snapshot)
                    # A probe may have crashed after the pre-lock read. Check
                    # again with the actual alias locks and transaction held.
                    self._require_no_open_probe(connection, account.aliases)
                    if recovery is not None:
                        recovery_journal = self._recovery_journal(
                            connection, snapshot, account, recovery[1]
                        )
                    epochs = [
                        row[0]
                        for alias in account.aliases
                        for row in connection.execute(
                            "SELECT process_epoch FROM platform_alias_heads WHERE digest=?",
                            (alias.digest,),
                        )
                    ]
                    epoch = max(epochs, default=0) + 1
                    if epoch > _MAX_EPOCH:
                        raise PlatformFenceError("platform_epoch_exhausted")
                    # All intersecting OS locks are held; a previous unretired owner
                    # is abandoned, never silently promoted into a recovered engine.
                    for alias in account.aliases:
                        connection.execute(
                            "UPDATE platform_process_claims SET phase='recovery_required',reason='abandoned_claim' "
                            "WHERE owner_id IN (SELECT owner_id FROM platform_alias_heads WHERE digest=?) "
                            "AND phase IN ('claim_pending','claimed_closed')",
                            (alias.digest,),
                        )
                    connection.execute(
                        "INSERT INTO platform_process_claims VALUES(?,?,?,?,?,?,?,NULL)",
                        (
                            str(owner),
                            str(snapshot.storage.store_id),
                            epoch,
                            account.aliases_bytes,
                            account.context.binding_bytes,
                            account.adapter_binding,
                            "claim_pending",
                        ),
                    )
                    for alias, descriptor in locks:
                        updated = connection.execute(
                            "UPDATE platform_alias_heads SET owner_id=?,process_epoch=? WHERE digest=?",
                            (str(owner), epoch, alias.digest),
                        )
                        if updated.rowcount == 0:
                            connection.execute(
                                "INSERT INTO platform_alias_heads VALUES(?,?,?,?,?,?)",
                                (
                                    alias.digest,
                                    canonical_platform_bytes(
                                        {
                                            "trading_mode": alias.trading_mode,
                                            "kind": alias.kind,
                                            "value": alias.value,
                                        }
                                    ),
                                    str(owner),
                                    epoch,
                                    *_identity(os.fstat(descriptor)),
                                ),
                            )
                if stop is None:
                    store._record_platform_process_binding(
                        account, self.binding.registry_id, owner, epoch
                    )
                else:
                    store._record_platform_process_binding(
                        account, self.binding.registry_id, owner, epoch, recovery_stop=stop
                    )
                snapshot = current_snapshot()
                with self._transaction() as connection:
                    self._check_snapshot(connection, snapshot)
                    if snapshot.current_owner_id != owner:
                        raise PlatformFenceError("platform_owner_stale")
                    connection.execute(
                        "UPDATE platform_process_claims SET phase='claimed_closed' WHERE owner_id=?",
                        (str(owner),),
                    )
                    connection.execute(
                        "UPDATE platform_store_bindings SET mutation_seq=MAX(mutation_seq,?) WHERE store_id=?",
                        (snapshot.storage.mutation_seq, str(snapshot.storage.store_id)),
                    )
                lease = PlatformProcessLease(
                    self,
                    store,
                    account,
                    owner,
                    epoch,
                    locks,
                    snapshot.storage.mutation_seq,
                    handoff=handoff,
                )
                if stop is None:
                    lease.assert_current()
                else:
                    lease._papertrade_journal = recovery_journal
                    with lease.papertrade_stop_action(stop):
                        pass
                self._leases[owner] = lease
                acquisition.pop_all()
                return lease
            except BaseException:
                for _, descriptor in reversed(locks):
                    _close(descriptor)
                raise

    async def claim_closed_async(
        self,
        store,
        account: PlatformAccountAliases,
        *,
        handoff_registry: RuntimeAuthorityRegistry | None = None,
    ):
        """Wait for claim cleanup before propagating cancellation to the caller."""
        claim = self.claim_closed
        if handoff_registry is not None:
            claim = partial(claim, handoff_registry=handoff_registry)
        task = asyncio.create_task(asyncio.to_thread(claim, store, account))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:

            async def complete(protected):
                while not protected.done():
                    try:
                        await asyncio.shield(protected)
                    except asyncio.CancelledError:
                        continue
                return protected.result()

            lease = await complete(task)
            cleanup = asyncio.create_task(asyncio.to_thread(lease.close))
            await complete(cleanup)
            raise

    def close(self) -> None:
        self._require_current()
        with self._mutex:
            if self._leases:
                raise PlatformFenceError("platform_owner_still_held")
            for descriptor in self._fds.values():
                _close(descriptor)
            self._fds.clear()


class PlatformProcessLease:
    """A held closed process claim, without any opening-release permission."""

    @property
    def phase(self) -> str:
        return "claimed_closed"

    @property
    def authority(self):
        return self._account.context.authority

    @property
    def context(self):
        """The signed context this process was claimed under, kept after a later command."""
        return self._account.context

    @property
    def owner_id(self) -> UUID:
        return self._owner_id

    @property
    def process_epoch(self) -> int:
        return self._process_epoch

    def __init__(
        self,
        registry,
        store,
        account,
        owner,
        epoch,
        locks,
        sequence,
        *,
        handoff: HandoffAccountLease | None = None,
    ):
        self._registry, self._store, self._account = registry, store, account
        self._owner_id, self._process_epoch = owner, epoch
        self._locks, self._sequence = locks, sequence
        self._pid, self._closed = os.getpid(), False
        self._state_lock = threading.RLock()
        self._handoff = handoff
        self._papertrade_journal: PlatformPapertradeJournal | None = None

    def __enter__(self):
        self.assert_current()
        return self

    def __exit__(self, *_error):
        self.close()

    def _require_open(self):
        if os.getpid() != self._pid or self._closed:
            raise PlatformFenceError("platform_owner_stale")

    def assert_current(self) -> None:
        snapshot = self._current_snapshot()
        with self._registry._transaction(write=False) as connection:
            self._assert_snapshot(connection, snapshot)
        self._remember(snapshot)

    def require_observed_account(self, inventory) -> None:
        """Match a fresh owner observation to the actual claimed adapter identity."""
        self._require_open()
        binding = json.loads(self._account.adapter_binding)
        source = inventory["scope"]["source"]
        if source is None or inventory["scope"]["connector"] != binding["connector"]:
            raise PlatformFenceError("platform_adapter_identity_differs")
        if self.authority.trading_mode == "sandbox":
            if source["kind"] != "sandbox_engine" or any(
                source[field] != binding[field] for field in ("venue", "account_id", "account_type")
            ):
                raise PlatformFenceError("platform_adapter_identity_differs")
        elif binding["connector"] == "papertrade":
            account = {
                field: binding[field] for field in ("chain_id", "exchange", "wallet_address")
            }
            if source != {"kind": "papertrade_venue_account", "account": account}:
                raise PlatformFenceError("platform_adapter_identity_differs")
            capture = inventory.get("native_capture")
            if isinstance(capture, dict) and capture.get("kind") == "papertrade_flat":
                journal = self._papertrade_journal
                if (
                    journal is None
                    or capture["native_journal_id"] != str(journal.journal_id)
                    or capture["native_checkpoint_revision"] > journal.minimum_revision
                ):
                    raise PlatformFenceError("platform_storage_binding_differs")
        elif binding["connector"] == "binance_perpetual":
            if source != {
                "kind": "binance_usdm_account",
                "network": binding["network"],
                "account_uid": binding["account_uid"],
            }:
                raise PlatformFenceError("platform_adapter_identity_differs")
        elif (
            source["kind"] != "sodex_venue_account"
            or source["main_wallet"].lower() != binding["wallet_address"].lower()
            or source["account_id"] != binding["account_id"]
        ):
            raise PlatformFenceError("platform_adapter_identity_differs")

    @contextmanager
    def dispatch_control(self, outbox_connection: sqlite3.Connection):
        """Hold the process lease while the opening writer admits a control action."""
        with self._state_lock:
            self._require_open()
            self._registry._require_current()
            snapshot = self._store.platform_process_snapshot_on_control(
                outbox_connection, self.authority
            )
            self._require_snapshot_identity(snapshot)
            with self._registry._transaction(write=False) as connection:
                self._assert_snapshot(connection, snapshot)
            yield
            self._require_open()
            self._registry._require_current()
            snapshot = self._store.platform_process_snapshot_on_control(
                outbox_connection, self.authority
            )
            self._require_snapshot_identity(snapshot)
            with self._registry._transaction(write=False) as connection:
                self._assert_snapshot(connection, snapshot)

    @contextmanager
    def retiring_dispatch_control(self, outbox_connection: sqlite3.Connection):
        """Hold the lease for an order action after a later command for the same spec.

        The ordinary hold proves the lease against the current desired command, which a
        later command has replaced. This keeps the context the lease was claimed with and
        proves instead that the later command keeps the spec and has not taken effect,
        then checks owner, epoch, claim, alias heads and lock files exactly as the
        ordinary hold does, before and after the action. ``assert_current`` and
        ``checkpoint`` stay strict: they still fail."""
        with self._state_lock:
            self._require_open()
            self._registry._require_current()
            snapshot = self._store.retiring_snapshot_on_control(
                outbox_connection, self._account.context
            )
            self._require_snapshot_identity(snapshot)
            with self._registry._transaction(write=False) as connection:
                self._assert_snapshot(connection, snapshot)
            yield
            self._require_open()
            self._registry._require_current()
            snapshot = self._store.retiring_snapshot_on_control(
                outbox_connection, self._account.context
            )
            self._require_snapshot_identity(snapshot)
            with self._registry._transaction(write=False) as connection:
                self._assert_snapshot(connection, snapshot)

    @contextmanager
    def papertrade_stop_action(self, verified):
        # Keep the desired writer locked while a bounded exit command is queued
        # on the original physical owner. The running order gate stays revoked.
        self._require_open()
        with (
            self._store._platform_control_writer(self.authority) as outbox_connection,
            self._state_lock,
        ):
            self._require_open()
            self._registry._require_current()
            snapshot = self._store.papertrade_stop_snapshot_on(
                outbox_connection, self._account.context, verified
            )
            self._require_snapshot_identity(snapshot)
            with self._registry._transaction(write=False) as connection:
                self._assert_snapshot(connection, snapshot)
            yield

    def _remember(self, snapshot) -> None:
        with self._state_lock:
            self._require_open()
            if snapshot.storage.mutation_seq < self._sequence:
                raise PlatformFenceError("platform_storage_continuity_regressed")
            self._sequence = snapshot.storage.mutation_seq

    def _current_snapshot(self):
        self._require_open()
        self._registry._require_current()
        snapshot = self._store.platform_process_snapshot(self._account.context.authority)
        self._require_snapshot_identity(snapshot)
        return snapshot

    def _require_snapshot_identity(self, snapshot) -> None:
        with self._state_lock:
            self._require_open()
            if (
                snapshot.current_owner_id != self.owner_id
                or snapshot.context.binding_bytes != self._account.context.binding_bytes
                or snapshot.storage.mutation_seq < self._sequence
            ):
                raise PlatformFenceError("platform_owner_stale")

    def _assert_snapshot(self, connection, snapshot) -> None:
        with self._state_lock:
            self._require_open()
            if snapshot.storage.mutation_seq < self._sequence:
                raise PlatformFenceError("platform_storage_continuity_regressed")
            self._assert_registry_snapshot(connection, snapshot)

    def _assert_registry_snapshot(self, connection, snapshot) -> None:
        if self._handoff is not None:
            try:
                self._handoff.assert_current()
            except (OSError, sqlite3.Error, RuntimeAuthorityError) as error:
                raise PlatformFenceError("platform_handoff_account_unavailable") from error
        self._registry._check_snapshot(connection, snapshot)
        self._require_registry_claim(connection)
        self._require_alias_locks(connection)
        journal = self._papertrade_journal
        if (
            journal is not None
            and self._registry._load_papertrade_journal(
                connection,
                self._account.context,
                snapshot.storage.store_id,
                journal.session_address,
            )
            != journal
        ):
            raise PlatformFenceError("platform_storage_binding_differs")

    def _require_registry_claim(self, connection) -> sqlite3.Row:
        claim = connection.execute(
            "SELECT * FROM platform_process_claims WHERE owner_id=?", (str(self.owner_id),)
        ).fetchone()
        if (
            claim is None
            or claim["phase"] != "claimed_closed"
            or claim["process_epoch"] != self.process_epoch
        ):
            raise PlatformFenceError("platform_owner_stale")
        return claim

    def _require_alias_locks(self, connection) -> None:
        for alias, descriptor in self._locks:
            path = self._registry.binding.authority_root / "locks" / (alias.digest + ".lock")
            _require_private(path, directory=False)
            head = connection.execute(
                "SELECT * FROM platform_alias_heads WHERE digest=?", (alias.digest,)
            ).fetchone()
            if (
                head is None
                or head["owner_id"] != str(self.owner_id)
                or head["process_epoch"] != self.process_epoch
                or _identity(path.lstat()) != _identity(os.fstat(descriptor))
                or _identity(os.fstat(descriptor)) != (head["device"], head["inode"])
            ):
                raise PlatformFenceError("platform_alias_lock_replaced")

    def bind_papertrade_journal(
        self, expected: PlatformPapertradeJournal, observed: RuntimeStoreIdentity
    ) -> None:
        snapshot = self._current_snapshot()
        with self._state_lock:
            if self._handoff is None or self._papertrade_journal is not None:
                raise PlatformFenceError("platform_storage_binding_differs")
            with self._registry._transaction() as connection:
                self._assert_snapshot(connection, snapshot)
                stored = self._registry._load_papertrade_journal(
                    connection,
                    self._account.context,
                    snapshot.storage.store_id,
                    expected.session_address,
                    initializing=True,
                )
                if stored != expected:
                    raise PlatformFenceError("platform_storage_binding_differs")
                saved = self._record_papertrade_journal(connection, stored, observed)
            self._papertrade_journal = saved

    @property
    def papertrade_native_strategy_id(self) -> str | None:
        return self.registered_papertrade_journal.native_strategy_id

    @property
    def registered_papertrade_journal(self) -> PlatformPapertradeJournal:
        self._require_open()
        with self._state_lock:
            self._require_open()
            journal = self._papertrade_journal
            if journal is None:
                raise PlatformFenceError("platform_storage_unregistered")
            return journal

    def bind_papertrade_native_strategy(self, strategy_id: str) -> None:
        """Remember the ID assigned by Native before opening the hold."""
        strategy_id = _checked_native_strategy_id(strategy_id)
        snapshot = self._current_snapshot()
        with self._state_lock:
            expected = self._papertrade_journal
            if expected is None or expected.journal_id is None:
                raise PlatformFenceError("platform_storage_unregistered")
            with self._registry._transaction() as connection:
                self._assert_snapshot(connection, snapshot)
                stored = self._registry._load_papertrade_journal(
                    connection,
                    self._account.context,
                    snapshot.storage.store_id,
                    expected.session_address,
                )
                if stored != expected or (
                    stored.native_strategy_id is not None
                    and stored.native_strategy_id != strategy_id
                ):
                    raise PlatformFenceError("platform_storage_binding_differs")
                if stored.native_strategy_id is None:
                    connection.execute(
                        "INSERT INTO platform_papertrade_native_strategies VALUES(?,?)",
                        (str(stored.journal_id), strategy_id),
                    )
            self._papertrade_journal = replace(stored, native_strategy_id=strategy_id)

    def checkpoint_papertrade_journal(self, observed: RuntimeStoreIdentity) -> None:
        """Retain the Native watermark even when STOP supersedes the desired state."""
        self._require_open()
        with self._registry._mutex, self._state_lock:
            self._require_open()
            expected = self._papertrade_journal
            if expected is None or self._handoff is None:
                raise PlatformFenceError("platform_storage_unregistered")
            try:
                self._handoff.assert_current(context=self._account.context)
            except (OSError, sqlite3.Error, RuntimeAuthorityError) as error:
                raise PlatformFenceError("platform_handoff_account_unavailable") from error
            with self._registry._transaction() as connection:
                claim = self._require_registry_claim(connection)
                self._require_alias_locks(connection)
                stored = self._registry._load_papertrade_journal(
                    connection,
                    self._account.context,
                    UUID(claim["store_id"]),
                    expected.session_address,
                )
                if stored != expected:
                    raise PlatformFenceError("platform_storage_binding_differs")
                saved = self._record_papertrade_journal(connection, stored, observed)
            self._papertrade_journal = saved

    def require_papertrade_journal(self, observed: RuntimeStoreIdentity) -> None:
        self._require_open()
        with self._state_lock:
            self._require_open()
            expected = self._papertrade_journal
            if (
                expected is None
                or observed.store_id != expected.journal_id
                or _papertrade_journal_file(expected.path) != expected.file_identity
            ):
                raise PlatformFenceError("platform_storage_binding_differs")
            if observed.sequence < expected.minimum_revision:
                raise PlatformFenceError("platform_storage_continuity_regressed")

    def _record_papertrade_journal(
        self, connection, expected: PlatformPapertradeJournal, observed: RuntimeStoreIdentity
    ) -> PlatformPapertradeJournal:
        if observed.store_id.int == 0 or not 1 <= observed.sequence <= _MAX_EPOCH:
            raise PlatformFenceError("platform_storage_identity_invalid")
        identity = _papertrade_journal_file(expected.path)
        if expected.journal_id is not None:
            if observed.store_id != expected.journal_id or identity != expected.file_identity:
                raise PlatformFenceError("platform_storage_replaced")
            if observed.sequence < expected.minimum_revision:
                raise PlatformFenceError("platform_storage_continuity_regressed")
        connection.execute(
            "UPDATE platform_papertrade_journals SET journal_id=?,device=?,inode=?,revision=? WHERE instance_id=?",
            (
                str(observed.store_id),
                *identity,
                observed.sequence,
                str(self.authority.deployment_instance_id),
            ),
        )
        return replace(
            expected,
            journal_id=observed.store_id,
            file_identity=identity,
            minimum_revision=observed.sequence,
        )

    def checkpoint(self) -> None:
        # Finish the outbox read before taking the registry writer; never hold two writers.
        self._checkpoint_snapshot(self._current_snapshot())

    def checkpoint_papertrade_stop(self, verified) -> None:
        """Fence a committed Native send receipt using the current signed STOP."""
        self._require_open()
        with self._store._outbox._platform_storage_read() as (connection, _):
            snapshot = self._store.papertrade_stop_snapshot_on(
                connection, self._account.context, verified
            )
        self._checkpoint_snapshot(snapshot)

    def _checkpoint_snapshot(self, snapshot) -> None:
        with self._registry._transaction() as connection:
            self._assert_snapshot(connection, snapshot)
            connection.execute(
                "UPDATE platform_store_bindings SET mutation_seq=MAX(mutation_seq,?) WHERE store_id=?",
                (snapshot.storage.mutation_seq, str(snapshot.storage.store_id)),
            )
        self._remember(snapshot)

    def _stopped_papertrade_witness(
        self, verified: VerifiedRunnerCommand, flat: SourceStopWitness
    ) -> tuple[PlatformProcessSnapshot, PlatformPapertradeStopWitness]:
        from custos.core.local_runtime_state import RuntimeStoreIdentity

        context = self._account.context
        if self._handoff is None:
            raise PlatformFenceError("platform_handoff_account_unavailable")
        original = self._handoff.require_platform_commit(context)
        with self._store._outbox._platform_storage_read() as (connection, _):
            snapshot = self._store.papertrade_stop_snapshot_on(connection, context, verified)
        self._require_snapshot_identity(snapshot)
        journal = self.registered_papertrade_journal
        selected = flat.checkpoint
        if (
            selected.journal_id != journal.journal_id
            or selected.session_address != journal.session_address
            or selected.checkpoint_revision > journal.minimum_revision
        ):
            raise PlatformFenceError("platform_storage_binding_differs")
        self.require_papertrade_journal(
            RuntimeStoreIdentity(selected.journal_id, journal.minimum_revision)
        )
        return snapshot, PlatformPapertradeStopWitness(
            deployment_instance_id=self.authority.deployment_instance_id,
            owner_id=self.owner_id,
            process_epoch=self.process_epoch,
            store_id=snapshot.storage.store_id,
            store_sequence=snapshot.storage.mutation_seq,
            account_scope=original.request.account_scope,
            handoff_commit_sha256=hashlib.sha256(original.canonical_payload().encode()).hexdigest(),
            stop_fingerprint=verified.command_fingerprint,
            stop_generation=verified.command.generation,
            stopped_at_unix=int(time.time()),
            flat=flat,
        )

    def _retire_closed(
        self, stopped: tuple[PlatformProcessSnapshot, PlatformPapertradeStopWitness] | None
    ) -> None:
        with self._state_lock, self._registry._transaction() as connection:
            self._require_open()
            self._require_registry_claim(connection)
            for alias, _ in self._locks:
                head = connection.execute(
                    "SELECT owner_id,process_epoch FROM platform_alias_heads WHERE digest=?",
                    (alias.digest,),
                ).fetchone()
                if head is None or tuple(head) != (str(self.owner_id), self.process_epoch):
                    raise PlatformFenceError("platform_owner_stale")
            if stopped is not None:
                snapshot, witness = stopped
                self._assert_snapshot(connection, snapshot)
                raw = witness.canonical_document()
                connection.execute(
                    "INSERT INTO platform_papertrade_stop_witnesses VALUES(?,?,?)",
                    (str(self.owner_id), raw, hashlib.sha256(raw).hexdigest()),
                )
                connection.execute(
                    "UPDATE platform_store_bindings SET mutation_seq=MAX(mutation_seq,?) WHERE store_id=?",
                    (witness.store_sequence, str(witness.store_id)),
                )
            connection.execute(
                "UPDATE platform_process_claims SET phase='retired' WHERE owner_id=?",
                (str(self.owner_id),),
            )

    def close(
        self, *, witnessed_stop: tuple[VerifiedRunnerCommand, SourceStopWitness] | None = None
    ) -> None:
        if os.getpid() == self._pid and self._closed:
            return
        self._require_open()
        stopped = (
            self._stopped_papertrade_witness(*witnessed_stop)
            if witnessed_stop is not None
            else None
        )
        with self._registry._mutex:
            if self._closed:
                return
            with self._state_lock:
                self._retire_closed(stopped)
                for _, descriptor in reversed(self._locks):
                    _close(descriptor)
                if self._handoff is not None:
                    self._handoff.close()
                self._closed = True
            self._registry._leases.pop(self.owner_id, None)
