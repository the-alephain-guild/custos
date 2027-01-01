"""Use one verified Binance key for a managed scope, even after a restart."""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from custos.core.account_violations import AccountViolation
from custos.core.credential_resolver import CredentialVaultV1

_REFUSED = "managed venue credential is not bound"


@dataclass(frozen=True, repr=False)
class ManagedVenueKey:
    vault: CredentialVaultV1
    database: Path
    tenant: str
    runner: str
    scope: str

    def _binding(self, record: dict[str, Any]) -> bytes:
        fields = [record.get("api_key"), record.get("api_secret"), record.get("scope_digest")]
        if not (
            all(isinstance(value, str) and value.strip() for value in fields)
            and record.get("permission_scope") == "trade_no_withdraw"
            and str(record.get("key_type", "HMAC")).upper() == "HMAC"
        ):
            raise ValueError(_REFUSED)
        # The hash is local to the private journal. It never enters a report,
        # a log or a signed message. Re-encrypting the same key is harmless.
        return hashlib.sha256(
            json.dumps(
                ["custos.managed.binance.v1", self.tenant, self.runner, self.scope, *fields],
                separators=(",", ":"),
            ).encode()
        ).digest()

    def _check(self, record: dict[str, Any], *, candidate: bool, install: bool = False) -> None:
        binding = self._binding(record)
        with closing(sqlite3.connect(self.database, timeout=3)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS managed_venue_key(
                id INTEGER PRIMARY KEY CHECK(id=1), binding BLOB NOT NULL CHECK(length(binding)=32))""")
            row = db.execute("SELECT binding FROM managed_venue_key WHERE id=1").fetchone()
            if row is not None:
                if not hmac.compare_digest(row[0], binding):
                    raise AccountViolation("binance_key_changed")
                return
            if not candidate:
                raise ValueError(_REFUSED)
            # A lost binding must never be rebuilt by trusting the current vault
            # over an existing approval or an unresolved exchange attempt.
            if db.execute("SELECT 1 FROM current_probe").fetchone() or (
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='order_probe_execution'"
                ).fetchone()
                and db.execute("SELECT 1 FROM order_probe_execution LIMIT 1").fetchone()
            ):
                raise ValueError(_REFUSED)
            if install:
                db.execute("INSERT INTO managed_venue_key VALUES(1,?)", (binding,))

    def candidate(self) -> dict[str, Any]:
        record = self.vault.decrypt(self.scope)
        self._check(record, candidate=True)
        return record

    def confirm(self, record: dict[str, Any]) -> None:
        """Install only after the actual preflight succeeded, before check-in."""
        self._check(record, candidate=True, install=True)

    def decrypt(self, credential_ref: str) -> dict[str, Any]:
        if credential_ref != self.scope:
            raise ValueError(_REFUSED)
        record = self.vault.decrypt(credential_ref)
        self._check(record, candidate=False)
        return record
