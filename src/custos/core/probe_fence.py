"""Exclude platform starts while a confirmed probe can still own an exchange order."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import UUID

from custos.core.order_probe_evidence import ConfirmedProbe, _canonical, _uuid
from custos.core.platform_process_fence import (
    PlatformProcessRegistry,
    _close,
    _identity,
    _require_private,
)
from custos.core.platform_process_identity import PlatformAccountAlias, PlatformFenceError


def _aliases(scope: str, uid: str) -> tuple[PlatformAccountAlias, PlatformAccountAlias]:
    if (
        str(UUID(scope)) != scope
        or UUID(scope).int == 0
        or not uid.isascii()
        or not uid.isdigit()
        or uid.startswith("0")
        or len(uid) > 16
        or int(uid) >= 2**53
    ):
        raise PlatformFenceError("platform_account_identity_invalid")
    return (
        PlatformAccountAlias("live", "credential_scope", scope),
        PlatformAccountAlias("live", "venue_binance_uid", f"binance:{uid}"),
    )


def _assert_retired(connection: sqlite3.Connection, alias: PlatformAccountAlias) -> None:
    row = connection.execute(
        """SELECT c.phase FROM platform_alias_heads h
           LEFT JOIN platform_process_claims c ON c.owner_id=h.owner_id
           WHERE h.digest=?""",
        (alias.digest,),
    ).fetchone()
    if row is not None and row["phase"] != "retired":
        raise PlatformFenceError("platform_account_occupied")


def _file(path: Path) -> tuple[int, int]:
    _require_private(path.parent, directory=True)
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o022
    ):
        raise PlatformFenceError("platform_registry_storage_unsafe")
    return _identity(info)


@dataclass(frozen=True, slots=True, repr=False)
class ProbeFence:
    registry: PlatformProcessRegistry
    database: Path
    machine_key_id: str

    def busy(self, scope: str, uid: str) -> bool:
        aliases = _aliases(scope, uid)
        try:
            with self.registry._mutex, self.registry._transaction(write=False) as db:
                for alias in aliases:
                    _assert_retired(db, alias)
                self.registry._require_no_open_probe(db, aliases)
        except PlatformFenceError as exc:
            if exc.reason_code == "platform_account_occupied":
                return True
            raise
        return False

    def pending(self, approval_id: str) -> bool:
        with self.registry._mutex, self.registry._transaction(write=False) as db:
            return (
                db.execute(
                    "SELECT 1 FROM platform_probe_holds WHERE approval_id=? AND closed=0",
                    (approval_id,),
                ).fetchone()
                is not None
            )

    @contextmanager
    def claim(self, expected: ConfirmedProbe) -> Iterator[ProbeLease]:
        _uuid(expected.approval_id)
        _uuid(expected.execution_id)
        aliases = _aliases(expected.credential_scope_id, expected.binance_uid)
        db_identity = _file(self.database)
        registry = self.registry
        with registry._mutex:
            locks = registry._lock_aliases(aliases, probe=True)
        try:
            digest = hashlib.sha256(
                _canonical(
                    {
                        "expected": asdict(expected),
                        "machine_key_id": self.machine_key_id,
                        "database": str(self.database),
                        "device_inode": db_identity,
                    }
                )
            ).hexdigest()
            lease = ProbeLease(self, expected, digest, db_identity, locks)
            lease.check()
            yield lease
        finally:
            for _, fd in reversed(locks):
                _close(fd)
            locks.clear()


@dataclass(frozen=True, slots=True, repr=False)
class ProbeLease:
    fence: ProbeFence
    expected: ConfirmedProbe
    binding: str
    database_identity: tuple[int, int]
    locks: list[tuple[PlatformAccountAlias, int]]

    def _check(self, db: sqlite3.Connection) -> bool:
        if len(self.locks) != 2 or _file(self.fence.database) != self.database_identity:
            raise PlatformFenceError("platform_owner_stale")
        for alias, fd in self.locks:
            path = self.fence.registry.binding.authority_root / "locks" / (alias.digest + ".lock")
            _require_private(path, directory=False)
            if _identity(path.lstat()) != _identity(os.fstat(fd)):
                raise PlatformFenceError("platform_alias_lock_replaced")
            _assert_retired(db, alias)
        records = db.execute(
            """SELECT * FROM platform_probe_holds WHERE approval_id=? OR execution_id=?
               OR (closed=0 AND (scope_alias=? OR account_alias=?))""",
            (
                self.expected.approval_id,
                self.expected.execution_id,
                self.locks[0][0].digest,
                self.locks[1][0].digest,
            ),
        ).fetchall()
        if records and (
            len(records) != 1
            or records[0]["closed"]
            or records[0]["binding_digest"] != self.binding
        ):
            raise PlatformFenceError("platform_account_occupied")
        return bool(records)

    def check(self) -> bool:
        registry = self.fence.registry
        with registry._mutex, registry._transaction(write=False) as db:
            return self._check(db)

    def arm(self) -> None:
        """Commit before the first possible network write. Never arm a second time."""
        registry = self.fence.registry
        with registry._mutex, registry._transaction() as db:
            if self._check(db):
                raise PlatformFenceError("platform_account_occupied")
            db.execute(
                """INSERT INTO platform_probe_holds
                (approval_id,execution_id,binding_digest,scope_alias,account_alias)
                VALUES(?,?,?,?,?)""",
                (
                    self.expected.approval_id,
                    self.expected.execution_id,
                    self.binding,
                    self.locks[0][0].digest,
                    self.locks[1][0].digest,
                ),
            )

    def finish_review(
        self, result: dict, release_reservation: Callable[[ProbeLease], None]
    ) -> None:
        """Retire only the negative decision verified against our own signed reading."""
        e = self.expected
        registry = self.fence.registry
        with registry._mutex, registry._transaction() as db:
            if (
                not self._check(db)
                or result["approval_id"] != e.approval_id
                or result["execution_id"] != e.execution_id
                or result["approval_digest"] != e.approval_digest
                or result["conclusion"] not in ("failed_reviewed", "not_booked")
            ):
                raise PlatformFenceError("platform_owner_stale")
            with closing(
                sqlite3.connect(self.fence.database.as_uri() + "?mode=ro", uri=True)
            ) as journal:
                row = journal.execute(
                    """SELECT binding,stopped FROM order_probe_execution
                       WHERE approval_id=? AND execution_id=? AND attempt IS NOT NULL
                         AND reviewed IS NULL AND closed IS NULL""",
                    (e.approval_id, e.execution_id),
                ).fetchone()
            if not row or row[0] != _canonical(asdict(e)) or row[1] is None:
                raise PlatformFenceError("platform_owner_stale")
            release_reservation(self)
            db.execute(
                "UPDATE platform_probe_holds SET closed=1 WHERE approval_id=? AND closed=0",
                (e.approval_id,),
            )

    def finish(self, release_reservation: Callable[[ProbeLease], None] | None = None) -> None:
        """Only after the authenticated closure and verifier handoff were both committed."""
        registry = self.fence.registry
        with registry._mutex, registry._transaction() as db:
            if not self._check(db):
                raise PlatformFenceError("platform_owner_stale")
            with closing(
                sqlite3.connect(self.fence.database.as_uri() + "?mode=ro", uri=True)
            ) as journal:
                row = journal.execute(
                    """SELECT e.binding,e.closed,e.evidence,p.pair
                       FROM order_probe_execution e JOIN current_probe p ON p.id=1
                       JOIN order_probe_observations o ON o.approval_id=e.approval_id
                       WHERE e.approval_id=? AND e.execution_id=? AND o.review_notice IS NULL
                       AND e.closed IS NOT NULL AND e.evidence IS NOT NULL""",
                    (self.expected.approval_id, self.expected.execution_id),
                ).fetchone()
            if not row:
                raise PlatformFenceError("platform_owner_stale")
            pair, closed = json.loads(row[3]), json.loads(row[1])
            if (
                row[0] != _canonical(asdict(self.expected))
                or pair["expected"] != asdict(self.expected)
                or row[2] != _canonical(pair["receipt"])
                or closed["disposition"] != "closed_passed"
                or closed["case"]["execution"]["execution_id"] != self.expected.execution_id
                or closed["case"]["approval"]["approval_id"] != self.expected.approval_id
            ):
                raise PlatformFenceError("platform_owner_stale")
            if release_reservation is not None:
                release_reservation(self)
            db.execute(
                "UPDATE platform_probe_holds SET closed=1 WHERE approval_id=? AND closed=0",
                (self.expected.approval_id,),
            )
