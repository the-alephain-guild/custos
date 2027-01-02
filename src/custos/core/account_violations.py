"""Private single-scope violation outbox. Never retain a venue error or secret."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from uuid import UUID, uuid4

from custos.core.machine_credential_vault import MachineCredentialHttpClient
from custos.core.order_probe_evidence import ConfirmedProbe, _time
from custos.core.utc_time import render_utc

_PATH = "/api/v1/runner/credential-scope-violations"


class AccountViolation(ValueError):
    """Only fixed, non-sensitive reason codes from a definitive venue observation."""


def setup(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS account_violation (
        tenant TEXT NOT NULL, runner TEXT NOT NULL, scope TEXT NOT NULL,
        report TEXT NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(tenant, runner, scope)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS account_last_check (
        id INTEGER PRIMARY KEY CHECK(id=1), approval TEXT NOT NULL, checked_at TEXT NOT NULL
    )""")


def enqueue(db: sqlite3.Connection, expected: ConfirmedProbe, now: datetime, reason: str) -> None:
    # No receipt list is needed. CONTROL revokes every unexpired verification,
    # including those for which a previous publication response was lost.
    report = json.dumps(
        {
            "schema_version": 1,
            "credential_scope_id": expected.credential_scope_id,
            "credential_scope_digest": expected.credential_scope_digest,
            "reason_code": "venue_credential_rejected:" + reason,
            "observed_at": render_utc(now),
            "availability_receipt_ids": [],
            "detail": None,
        },
        sort_keys=True,
    )
    db.execute(
        """INSERT INTO account_violation(tenant,runner,scope,report) VALUES(?,?,?,?)
        ON CONFLICT(tenant,runner,scope) DO UPDATE SET report=excluded.report,confirmed=0
        WHERE account_violation.confirmed=1""",
        (expected.tenant_id, expected.runner_id, expected.credential_scope_id, report),
    )
    db.commit()


def drain(
    db: sqlite3.Connection, client: MachineCredentialHttpClient, scope: UUID, now: datetime
) -> datetime | None:
    """Retry before inspecting the current probe, even if its evidence has expired."""
    identity = client.credential
    key = (identity.tenant_id, str(identity.runner_id), str(scope))
    row = db.execute(
        "SELECT report,confirmed FROM account_violation WHERE tenant=? AND runner=? AND scope=?",
        key,
    ).fetchone()
    if not row:
        return None
    body = json.loads(row[0])
    if not row[1]:
        identity.assert_active(now=now)
        client.verify_active(require_live=True)
        reply = client.post(_PATH, body, correlation_id=uuid4())
        if not (
            type(reply.get("schema_version")) is int
            and reply["schema_version"] == 1
            and reply.get("scope_sealed") is True
            and reply.get("credential_scope_id") == str(scope)
            and UUID(reply["violation_id"]).int
            and UUID(reply["seal_id"]).int
            and type(reply.get("replayed")) is bool
            and isinstance(reply.get("revoked_availability_receipt_ids"), list)
        ):
            raise ValueError("unconfirmed account protection")
        _time(reply["recorded_at"])
        db.execute(
            """UPDATE account_violation SET confirmed=1
            WHERE tenant=? AND runner=? AND scope=? AND report=?""",
            (*key, row[0]),
        )
        db.commit()
    return _time(body["observed_at"])
