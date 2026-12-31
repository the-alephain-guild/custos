"""Run the local Demo observer with a fresh venue reconciliation on every poll."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Protocol
from uuid import UUID, uuid4

from custos.core.execution_history import ExecutionHistoryRun
from custos.core.local_runtime_state import RuntimeStoreIdentity
from custos.core.log import get_logger
from custos.core.runner_fact_producer import VenueLedgerEvidence
from custos.engines.nautilus.cex_recovery import (
    CexFundingSource,
    CexRecoveryError,
    CexRecoveryScope,
    CexRecoverySource,
    CexRecoveryStatus,
    CexRecoveryStore,
    reconcile_cex,
    reconcile_funding,
)
from custos.engines.nautilus.ledger_http import VenueLedgerError
from custos.local.cex_vault import validate_cex_alias

_log = get_logger("custos.nautilus_host.local_cex")


class DemoRecoverySource(CexRecoverySource, Protocol):
    async def validate_recovery_account(self) -> None: ...

    async def collect_recovery(self, start: datetime, cutoff: datetime) -> VenueLedgerEvidence: ...


@dataclass(frozen=True)
class _ObserverLock:
    path: Path
    identity: tuple[int, int]

    def assert_current(self) -> None:
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            raise CexRecoveryError("CEX observer lock is missing or replaced") from None
        if (info.st_dev, info.st_ino) != self.identity:
            raise CexRecoveryError("CEX observer lock is missing or replaced")


def _private_directory(path: Path) -> None:
    info = path.lstat()
    if (
        path.resolve(strict=True) != path
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
        raise CexRecoveryError("CEX observer state directory must be private")


@contextmanager
def _exclusive_observer(directory: Path, *, initialize: bool) -> Iterator[_ObserverLock]:
    path = directory / "observer.lock"
    flags = os.O_NOFOLLOW | os.O_RDWR | os.O_NONBLOCK
    if initialize:
        flags |= os.O_CREAT | os.O_EXCL
    try:
        descriptor = os.open(path, flags, 0o600)
    except FileNotFoundError:
        raise CexRecoveryError("CEX observer state is not initialized or lock is missing") from None
    except FileExistsError:
        raise CexRecoveryError("CEX observer registration already exists") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise CexRecoveryError("CEX observer lock is not private")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CexRecoveryError("CEX observer is already running") from None
        lock = _ObserverLock(path, (info.st_dev, info.st_ino))
        lock.assert_current()
        yield lock
    finally:
        os.close(descriptor)


def _read_pin(path: Path, lock: _ObserverLock) -> RuntimeStoreIdentity:
    lock.assert_current()
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise CexRecoveryError("CEX observer state is not initialized") from None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise CexRecoveryError("CEX observer checkpoint is not private")
        try:
            store_id, sequence, lock_identity = json.loads(stream.read(256))
            identity = RuntimeStoreIdentity(UUID(store_id), sequence)
        except (ValueError, TypeError, AttributeError):
            raise CexRecoveryError("CEX observer checkpoint is invalid") from None
        if lock_identity != list(lock.identity):
            raise CexRecoveryError("CEX observer checkpoint belongs to another lock")
        return identity


def _write_pin(
    path: Path, identity: RuntimeStoreIdentity, lock: _ObserverLock, *, create: bool = False
) -> None:
    lock.assert_current()
    if not create:
        before = _read_pin(path, lock)
        if before.store_id != identity.store_id or before.sequence > identity.sequence:
            raise CexRecoveryError("CEX observer checkpoint cannot move backwards")
    with NamedTemporaryFile(dir=path.parent, prefix=".checkpoint-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(
                json.dumps([str(identity.store_id), identity.sequence, lock.identity]).encode()
            )
            stream.flush()
            os.fsync(stream.fileno())
            lock.assert_current()
            if create:
                os.link(temporary, path)
            else:
                os.replace(temporary, path)
            lock.assert_current()
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


async def _with_funding_wallet(
    store: CexRecoveryStore, source: CexFundingSource, status: CexRecoveryStatus
) -> CexRecoveryStatus:
    recorded = None
    try:
        recorded = await reconcile_funding(store, source, through=status.covered_through)
    except (OSError, VenueLedgerError) as error:
        _log.warning("cex_funding_wallet_unread", reason=type(error).__name__)
    return replace(
        status,
        funding_covered_through=store.funding_coverage().covered_through,
        funding_movement_count=recorded,
    )


async def run_local_cex_observer(
    root: Path,
    credential_alias: str,
    pair: str,
    source: DemoRecoverySource,
    *,
    initialize: bool = False,
    interval: float = 30,
    stop: asyncio.Event | None = None,
    report: Callable[[str, CexRecoveryStatus | None], None] | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> CexRecoveryStatus | None:
    """Observe once or until stopped. No status from an earlier attempt authorizes work."""
    if source.recovery_mode != "testnet" or interval <= 0 or (stop is not None and report is None):
        raise CexRecoveryError("CEX observer requires a Demo scope and a valid poll interval")
    scope = CexRecoveryScope(source.recovery_connector, "testnet", pair, source.recovery_credential)
    validate_cex_alias(credential_alias)
    _private_directory(root)
    directory = root / f"cex-observer-{scope.connector}-{credential_alias}"
    if initialize:
        directory.mkdir(mode=0o700, exist_ok=True)
    elif not os.path.lexists(directory):
        raise CexRecoveryError("CEX observer state is not initialized")
    _private_directory(directory)
    pin = directory / "minimum-version.json"
    database = directory / "history.sqlite3"
    if initialize and (os.path.lexists(pin) or os.path.lexists(database)):
        raise CexRecoveryError("CEX observer registration already exists")
    with _exclusive_observer(directory, initialize=initialize) as lock:
        if initialize:
            if os.path.lexists(pin) or os.path.lexists(database):
                raise CexRecoveryError("CEX observer registration already exists")
            digest = hashlib.sha256(
                json.dumps(
                    ["local-demo-observer", scope.connector, pair, credential_alias]
                ).encode()
            ).hexdigest()
            store = CexRecoveryStore.initialize(
                database,
                scope=scope,
                run=ExecutionHistoryRun(
                    uuid4(), "testnet", "offline_unsigned", None, scope.connector, None, digest
                ),
                authorization_digest=digest,
                authorization_epoch=1,
                coverage_from=now().replace(microsecond=0) - timedelta(seconds=1),
            )
            _write_pin(pin, store.identity(), lock, create=True)
        else:
            store = CexRecoveryStore.open(
                database, scope=scope, expected=_read_pin(pin, lock), observer=True
            )
        while stop is None or not stop.is_set():
            try:
                lock.assert_current()
                status = await reconcile_cex(
                    store,
                    source,
                    now=now,
                    account_check=source.validate_recovery_account,
                    wallet_reader=source.collect_recovery,
                )
                _write_pin(pin, store.identity(), lock)
                if scope.connector == "okx_perpetual":
                    status = await _with_funding_wallet(store, source, status)
                    _write_pin(pin, store.identity(), lock)
            except (OSError, ValueError, RuntimeError):
                if stop is None:
                    raise
                report("recovery_required", None)
            else:
                if stop is None:
                    return status
                report("reconciled", status)
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
            except TimeoutError:
                pass
    return None
