"""Copies of a run's execution history that can be checked and opened again.

An archive is evidence. It grants no lease and proves no venue state: a store restored
from an older archive carries its older revision, which the runtime registry refuses.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from custos.core.execution_history import ExecutionHistoryRun, read_history
from custos.core.runtime_authority import RuntimeAuthorityError, RuntimeStorageUnavailable

DATABASE_NAME = "execution.sqlite3"
MANIFEST_NAME = "manifest.json"
_SCHEMA = "custos.execution-history-archive.v1"
_MAX_MANIFEST_BYTES = 16 * 1024 * 1024
_SIDECARS = ("-wal", "-shm", "-journal")
_PAGE = 1000
_CHUNK = 1024 * 1024
_DIGEST = re.compile(r"[0-9a-f]{64}")


class HistoryArchiveError(RuntimeStorageUnavailable):
    """An execution history archive cannot be written, trusted or restored."""


@dataclass(frozen=True)
class ArchivedRun:
    run_id: UUID
    mode: str
    origin: str
    connector: str
    legacy_through: int
    head: int
    events_sha256: str


@dataclass(frozen=True)
class HistoryArchive:
    store_kind: str
    store_id: UUID
    revision: int
    runs: tuple[ArchivedRun, ...]
    database_sha256: str
    manifest_sha256: str


@dataclass(frozen=True)
class _Contents:
    store_kind: str
    store_id: UUID
    revision: int
    runs: tuple[ArchivedRun, ...]


def export_history(store: Path, output: Path) -> HistoryArchive:
    """Copy one committed state of a live or stopped store into a new archive directory."""
    source = _regular_file(store, "execution store")
    output = _new_path(output)
    with _storage_errors("execution history export failed"):
        output.mkdir(mode=0o700)
    try:
        with _storage_errors("execution history export failed"):
            database = output / DATABASE_NAME
            _create(database).close()
            with (
                closing(sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)) as origin,
                closing(sqlite3.connect(database)) as copy,
            ):
                origin.backup(copy)
                # A write-ahead log would leave part of the archive outside its digest.
                copy.execute("PRAGMA journal_mode=DELETE")
            contents = _read_contents(database)
            with database.open("rb+") as stream:
                digest = _sha256(stream)
                os.fsync(stream.fileno())
            manifest = _manifest(contents, digest)
            with _create(output / MANIFEST_NAME) as stream:
                stream.write(manifest)
                stream.flush()
                os.fsync(stream.fileno())
            _sync_directory(output)
            _sync_directory(output.parent)
    except BaseException:
        _discard_export(output)
        raise
    return _archive(contents, digest, manifest)


def verify_history(archive: Path, *, expected_sha256: str | None = None) -> HistoryArchive:
    """Recompute everything the manifest states from the archived database.

    The manifest is not signed. ``expected_sha256``, recorded at export and kept elsewhere,
    is what tells a replaced archive from the original one.
    """
    if expected_sha256 is not None and not _DIGEST.fullmatch(expected_sha256):
        raise HistoryArchiveError("the recorded digest is not a SHA-256 value")
    if archive.is_symlink() or not archive.is_dir():
        raise HistoryArchiveError("execution history archive is missing or replaced")
    with _storage_errors("execution history archive cannot be read"):
        path = _regular_file(archive / MANIFEST_NAME, "archive manifest")
        with path.open("rb") as stream:
            manifest = stream.read(_MAX_MANIFEST_BYTES + 1)
        if len(manifest) > _MAX_MANIFEST_BYTES:
            raise HistoryArchiveError("archive manifest is too large")
        if expected_sha256 not in (None, hashlib.sha256(manifest).hexdigest()):
            raise HistoryArchiveError("archive manifest differs from the recorded digest")
        database = _regular_file(archive / DATABASE_NAME, "archived database")
        with database.open("rb") as stream:
            digest = _sha256(stream)
        if _stated_digest(manifest) != digest:
            raise HistoryArchiveError("archived database differs from its manifest")
        contents = _read_contents(database)
        if _manifest(contents, digest) != manifest:
            raise HistoryArchiveError("archive manifest does not describe its database")
    return _archive(contents, digest, manifest)


def restore_history(
    archive: Path, output: Path, *, expected_sha256: str | None = None
) -> HistoryArchive:
    """Write the archived store to a path that does not exist yet."""
    verified = verify_history(archive, expected_sha256=expected_sha256)
    output = _new_path(output)
    # SQLite would apply a leftover log to the restored store, and it may hold later events.
    if any(os.path.lexists(output.with_name(output.name + suffix)) for suffix in _SIDECARS):
        raise HistoryArchiveError("a log beside the output path belongs to another store")
    with _storage_errors("execution history restore failed"):
        target = _create(output)
    try:
        with _storage_errors("execution history restore failed"):
            copied = hashlib.sha256()
            with target, (archive / DATABASE_NAME).open("rb") as source:
                while chunk := source.read(_CHUNK):
                    copied.update(chunk)
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            if copied.hexdigest() != verified.database_sha256:
                raise HistoryArchiveError("archived database changed while it was restored")
            with closing(sqlite3.connect(output)) as connection:
                mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode != "wal":
                raise HistoryArchiveError("restored store cannot use a write-ahead log")
            _sync_directory(output.parent)
    except BaseException:
        for suffix in (*_SIDECARS, ""):
            output.with_name(output.name + suffix).unlink(missing_ok=True)
        raise
    return verified


def _read_contents(database: Path) -> _Contents:
    with closing(
        sqlite3.connect(f"{database.as_uri()}?mode=ro&immutable=1", uri=True)
    ) as connection:
        if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise HistoryArchiveError("execution store fails its integrity check")
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise HistoryArchiveError("execution store has broken references")
        tables = {
            name
            for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if not {"execution_history_run", "execution_history_event"} <= tables:
            raise HistoryArchiveError("execution store has no bound execution history")
        if "execution_meta" in tables:
            kind = "execution_events"
            rows = connection.execute("SELECT store_id FROM execution_meta").fetchall()
            revision = connection.execute(
                "SELECT COALESCE(MAX(sequence),0) FROM execution_event"
            ).fetchone()[0]
            identities = [(store_id, revision) for (store_id,) in rows]
        elif "cex_recovery" in tables:
            kind = "cex_recovery"
            identities = connection.execute("SELECT store_id,revision FROM cex_recovery").fetchall()
        else:
            raise HistoryArchiveError("execution store kind is not supported")
        if len(identities) != 1:
            raise HistoryArchiveError("execution store identity is missing or ambiguous")
        run_ids = [
            UUID(run_id)
            for (run_id,) in connection.execute(
                "SELECT run_id FROM execution_history_run ORDER BY run_id"
            )
        ]
        if not run_ids:
            raise HistoryArchiveError("execution store has no bound execution history")
        return _Contents(
            kind,
            UUID(identities[0][0]),
            identities[0][1],
            tuple(_read_run(connection, run_id) for run_id in run_ids),
        )


def _read_run(connection: sqlite3.Connection, run_id: UUID) -> ArchivedRun:
    events = hashlib.sha256()
    after = 0
    while True:
        batch = read_history(connection, run_id, after=after, limit=_PAGE)
        for event in batch.events:
            events.update(_canonical(asdict(event)))
        after += len(batch.events)
        if after == batch.head:
            break
    run: ExecutionHistoryRun = batch.run
    if run.run_id != run_id:
        raise HistoryArchiveError("execution history run differs from its index")
    return ArchivedRun(
        run_id,
        run.mode,
        run.origin,
        run.connector,
        batch.legacy_through,
        batch.head,
        events.hexdigest(),
    )


def _canonical(document: object) -> bytes:
    return (
        json.dumps(document, default=str, sort_keys=True, separators=(",", ":"), allow_nan=False)
        + "\n"
    ).encode()


def _manifest(contents: _Contents, database_sha256: str) -> bytes:
    return _canonical({"schema": _SCHEMA, "database_sha256": database_sha256, **asdict(contents)})


def _stated_digest(manifest: bytes) -> object:
    try:
        document = json.loads(manifest)
    except ValueError as error:
        raise HistoryArchiveError("archive manifest is not valid JSON") from error
    if not isinstance(document, dict) or document.get("schema") != _SCHEMA:
        raise HistoryArchiveError("archive manifest schema is not supported")
    return document.get("database_sha256")


def _archive(contents: _Contents, database_sha256: str, manifest: bytes) -> HistoryArchive:
    return HistoryArchive(
        contents.store_kind,
        contents.store_id,
        contents.revision,
        contents.runs,
        database_sha256,
        hashlib.sha256(manifest).hexdigest(),
    )


def _regular_file(path: Path, name: str) -> Path:
    path = path.absolute()
    try:
        regular = stat.S_ISREG(path.lstat().st_mode)
    except OSError as error:
        raise HistoryArchiveError(f"{name} is missing") from error
    if not regular:
        raise HistoryArchiveError(f"{name} must be a regular file")
    return path


def _new_path(path: Path) -> Path:
    path = path.absolute()
    if os.path.lexists(path):
        raise HistoryArchiveError("the output path already exists")
    if not path.parent.is_dir():
        raise HistoryArchiveError("the output directory does not exist")
    return path


def _create(path: Path) -> BinaryIO:
    return os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb"
    )


def _sha256(stream: BinaryIO) -> str:
    digest = hashlib.sha256()
    while chunk := stream.read(_CHUNK):
        digest.update(chunk)
    return digest.hexdigest()


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _discard_export(output: Path) -> None:
    for name in (MANIFEST_NAME, DATABASE_NAME):
        for suffix in (*_SIDECARS, ""):
            (output / (name + suffix)).unlink(missing_ok=True)
    output.rmdir()


@contextmanager
def _storage_errors(message: str) -> Iterator[None]:
    try:
        yield
    except (HistoryArchiveError, RuntimeStorageUnavailable, RuntimeAuthorityError):
        raise
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as error:
        raise HistoryArchiveError(message) from error
