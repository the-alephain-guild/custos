"""Read a stopped node on a read-only mount without synthesizing WAL files."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

# Scoped to the two original files while the offline command holds the node
# lock. Other readers, in particular the daemon, keep normal SQLite locking.
_clean: ContextVar[frozenset[Path]] = ContextVar("clean_offline_stores", default=frozenset())


def store_uri(path: Path, *, read_only: bool) -> str:
    if not read_only:
        return path.as_uri() + "?mode=rw"
    if path in _clean.get():
        return path.as_uri() + "?mode=ro&immutable=1"
    return path.as_uri() + "?mode=ro"


def _fingerprint(path: Path) -> tuple[int, ...]:
    st = path.lstat()
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_nlink != 1
        or st.st_uid != os.geteuid()
        or st.st_mode & 0o077
        or path.resolve(strict=True) != path
        or not os.statvfs(path).f_flag & os.ST_RDONLY
    ):
        raise ValueError("expected a private read-only database")
    directory = path.parent.stat()
    stamp: tuple[int, ...] = (
        st.st_dev,
        st.st_ino,
        st.st_size,
        st.st_mtime_ns,
        st.st_ctime_ns,
        directory.st_ctime_ns,
    )
    # A previous read-only connection can leave a zero-length WAL and its
    # shared-memory index. Without WAL frames there are no commits to replay.
    empty_wal = False
    for suffix in ("-journal", "-wal", "-shm"):
        try:
            sidecar = path.with_name(path.name + suffix).lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(sidecar.st_mode) or sidecar.st_nlink != 1:
            raise ValueError("unsafe SQLite sidecar")
        if suffix == "-wal" and sidecar.st_size == 0:
            empty_wal = True
        elif suffix != "-shm" or not empty_wal:
            raise ValueError("offline ledger needs a clean shutdown")
        stamp += (sidecar.st_dev, sidecar.st_ino, sidecar.st_size, sidecar.st_ctime_ns)
    return stamp


@contextmanager
def stopped_databases(outbox: Path, registry: Path) -> Iterator[None]:
    """A clean WAL-mode DB otherwise needs a writable parent to recreate -shm.

    Never ignore a journal. Refuse a writer, an interrupted shutdown, a
    writable mount or any change during readback. Publish only after exit.
    """
    import fcntl

    descriptor = os.open(outbox.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        paths = (outbox, registry)
        before = [_fingerprint(path) for path in paths]
        token = _clean.set(frozenset(paths))
        try:
            yield
        finally:
            _clean.reset(token)
        if not os.path.samestat(os.fstat(descriptor), outbox.parent.stat()) or before != [
            _fingerprint(path) for path in paths
        ]:
            raise ValueError("offline storage changed")
    finally:
        os.close(descriptor)
