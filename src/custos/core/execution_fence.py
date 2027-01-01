"""Mutual exclusion between the managed LIVE executor and its offline account reader.

The reader is a separate process with no command subscription. A signed read
extends the restart hold beyond the full decision window, even on process exit.
Only the existing registered state tree may be used for review.
"""

from __future__ import annotations

import os
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TypedDict
from uuid import uuid4

_MARKER = ".account-review-until"
# Cover the original ten-minute review deadline and permitted clock skew.
_HOLD_SECONDS = 660


def _check(ok: bool) -> None:
    if not ok:
        raise RuntimeError("account review fence unavailable")


class Reservation(TypedDict):
    session_id: str
    checked_at_ms: int
    held_until: int


class ExecutionFence:
    def __init__(self, directory: Path, descriptor: int, review: bool):
        self.directory = directory
        self._fd = descriptor
        self._review = review
        self._pid = os.getpid()
        self._session = uuid4()

    def _current(self) -> None:
        _check(self._fd >= 0 and self._pid == os.getpid())
        meta = self.directory.lstat()
        _check(stat.S_ISDIR(meta.st_mode) and os.path.samestat(meta, os.fstat(self._fd)))

    def _until(self) -> int:
        try:
            fd = os.open(_MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self._fd)
        except FileNotFoundError:
            return 0
        try:
            meta = os.fstat(fd)
            _check(
                stat.S_ISREG(meta.st_mode)
                and meta.st_nlink == 1
                and meta.st_uid == os.geteuid()
                and not (meta.st_mode & 0o077)
            )
            data = os.read(fd, 32)
            _check(len(data) == meta.st_size and 1 <= len(data) <= 16 and data.isdigit())
            return int(data)
        finally:
            os.close(fd)

    def check_reader(self) -> None:
        self._current()
        _check(self._review)

    def reserve(self, expires_at: int, now_ms: int) -> Reservation:
        self._current()
        _check(self._review and now_ms // 1000 < expires_at <= now_ms // 1000 + 150)
        until = max(self._until(), expires_at + _HOLD_SECONDS)
        tmp = f"{_MARKER}.{uuid4()}"
        fd = os.open(
            tmp, os.O_CREAT | os.O_WRONLY | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self._fd
        )
        try:
            data = str(until).encode("ascii")
            _check(os.write(fd, data) == len(data))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, _MARKER, src_dir_fd=self._fd, dst_dir_fd=self._fd)
        os.fsync(self._fd)
        self.confirm(until)
        return {"session_id": str(self._session), "checked_at_ms": now_ms, "held_until": until}

    def confirm(self, until: int) -> None:
        self._current()
        _check(self._review and self._until() == until)

    def close(self) -> None:
        fd, self._fd = self._fd, -1
        if fd >= 0:
            os.close(fd)


@contextmanager
def execution_fence(
    root: Path, *, review: bool, clock: Callable[[], float] = time.time
) -> Iterator[ExecutionFence]:
    import fcntl

    directory = root / "state"
    if not review:
        directory.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    fence = ExecutionFence(directory, fd, review)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fence._current()
        if not review and fence._until() > clock():
            raise RuntimeError("execution remains disabled during account review")
        yield fence
    finally:
        fence.close()
