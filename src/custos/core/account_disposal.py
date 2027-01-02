"""Read a stopped deployment's managed account for human disposal review.

A disabled futures permission is observable only while the original key can
still read both ledgers. A rejected, rotated or unreadable key proves nothing.
These observations never grant a claim or place, cancel or alter an order.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import structlog

from custos.core.account_verification import AccountVerifier
from custos.core.execution_fence import ExecutionFence
from custos.core.managed_venue_key import ManagedVenueKey
from custos.core.order_probe_evidence import _canonical
from custos.core.venue_proxy import venue_proxy_from_environment
from custos.engines.nautilus.binance_account_reader import BinanceAccountReader, KeyPermissions
from custos.engines.nautilus.binance_key_restrictions import KeyRestrictionsCode
from custos.engines.nautilus.binance_rest import BinanceRestClient, RestLimits

ANSWER = "/api/v1/runner-account-disposals/answer"
DOMAIN = b"CRUCIBLE-ACCOUNT-DISPOSAL-READ-V1\0"
PURPOSE = "account_disposal"
_LOG = structlog.get_logger(__name__)
# Require all the normal safety checks, except that the trade permission
# must now be explicitly disabled. No open-ended list of permitted flags.
_READ_ONLY = KeyPermissions(
    False, False, False, True, (KeyRestrictionsCode.FUTURES_DISABLED.value,)
)


@dataclass(frozen=True, slots=True)
class Vacancy:
    account_uid: str
    disabled_at_ms: int
    observed_at_ms: int
    checks: int = 2
    positions: int = 0
    open_orders: int = 0
    conditional_orders: int = 0


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("account vacancy not established")


def _require_no_unfinished_probe(v: AccountVerifier) -> None:
    with closing(sqlite3.connect(v.database.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='order_probe_execution'"
        ).fetchone():
            _require(
                db.execute(
                    "SELECT 1 FROM order_probe_execution WHERE closed IS NULL LIMIT 1"
                ).fetchone()
                is None
            )


def _reader(v: AccountVerifier, digest: str) -> BinanceAccountReader:
    vault = v.vault
    key = v.client.credential
    if not isinstance(vault, ManagedVenueKey):
        raise ValueError("managed account binding required")
    _require(
        vault.scope == str(v.scope_id)
        and vault.database == v.database
        and vault.tenant == key.tenant_id
        and vault.runner == str(key.runner_id)
    )
    _require_no_unfinished_probe(v)
    # decrypt() requires the pre-existing local key binding, unlike candidate().
    credential = vault.decrypt(str(v.scope_id))
    _require(credential.get("scope_digest") == digest)
    transport = BinanceRestClient(
        trading_mode="live",
        credential=credential,
        proxy=venue_proxy_from_environment(os.environ),
        limits=RestLimits(connect_secs=3, read_secs=5, total_secs=5, receive_window_ms=5000),
    )
    return BinanceAccountReader(transport.reads(), whole_secs=30)


def observe(
    verifier: AccountVerifier,
    job: dict[str, Any],
    stop: asyncio.Event,
    clock: Callable[[], datetime],
) -> Vacancy:
    """Called only for a verified, short-lived, deployment-bound job."""
    target = job["target"]
    uid = target["binance_uid"]
    started = int(clock().timestamp() * 1000)
    _require((job["issued_at"] - 30) * 1000 <= started < job["expires_at"] * 1000)
    reader = _reader(verifier, target["credential_scope_digest"])
    venue = reader.clock().value
    _require(0 <= venue.uncertain_ms and abs(venue.ahead_ms) + venue.uncertain_ms <= 30000)
    previous = None
    last = started
    disabled = 0
    for _ in range(2):
        _require(not stop.is_set() and clock().timestamp() < job["expires_at"])
        permissions = reader.key_permissions()
        _require(permissions.value == _READ_ONLY and last <= permissions.read_at_ms)
        if not disabled:
            disabled = permissions.read_at_ms
        account = reader.account_uid()
        _require(str(account.value) == uid and account.read_at_ms >= permissions.read_at_ms)
        # No symbol filter. account() checks every position, ordinary order and
        # conditional order and raises on malformed or missing responses.
        snapshot = reader.account([])
        value = snapshot.value
        _require(
            snapshot.read_at_ms >= account.read_at_ms
            and value.multi_assets_margin is False
            and value.dual_side_position is False
            and not value.positions
            and not value.open_orders
            and len({asset for asset, _ in value.assets}) == len(value.assets)
            and any(asset == "USDT" for asset, _amount in value.assets)
            and (previous is None or previous == value)
        )
        previous = value
        last = snapshot.read_at_ms
    final = reader.key_permissions()
    finished = int(clock().timestamp() * 1000)
    _require(
        final.value == _READ_ONLY
        and last <= final.read_at_ms <= finished
        and 0 <= finished - started <= 90_000
        and finished < job["expires_at"] * 1000
        and not stop.is_set()
    )
    _require_no_unfinished_probe(verifier)
    return Vacancy(uid, disabled, final.read_at_ms)


def _record(verifier: AccountVerifier, job: dict[str, Any], body: dict[str, Any]) -> None:
    # Keep exactly the two canonical payloads, without vault material or balances.
    # Only the platform's authenticated request receipt proves delivery.
    with (
        closing(
            sqlite3.connect(verifier.database.as_uri() + "?mode=rw", uri=True, timeout=3)
        ) as db,
        db,
    ):
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS account_review_observation(
            read_id TEXT PRIMARY KEY NOT NULL, job BLOB NOT NULL, answer BLOB NOT NULL)""")
        db.execute(
            "INSERT INTO account_review_observation VALUES(?,?,?)",
            (job["read_id"], _canonical(job), _canonical(body)),
        )


def answer(
    verifier: AccountVerifier,
    job: dict[str, Any],
    stop: asyncio.Event,
    clock: Callable[[], datetime],
    fence: ExecutionFence | None = None,
) -> bool:
    client = verifier.client
    result = None
    offline = None
    lease = None
    checked = None
    try:
        client.verify_active(require_live=True)
        if stop.is_set():
            return False
        if fence is not None:
            _require(fence.directory / "account-verification" == verifier.database.parent)
            fence.check_reader()
            checked = int(clock().timestamp() * 1000)
        result = observe(verifier, job, stop, clock)
        if fence is not None:
            _require(checked is not None and checked <= result.disabled_at_ms)
            # The process lock covers the reads. Only persist a restart hold
            # after success, so a pending probe can still be recovered.
            lease = fence.reserve(job["expires_at"], checked)
            offline = {**lease, "job_digest": hashlib.sha256(_canonical(job)).hexdigest()}
    except Exception:
        # A venue error can contain private parameters. An empty answer is a
        # failed read and must never be interpreted as an empty account.
        result = None
        offline = None
        _LOG.warning("account_disposal_read_unavailable")
    now = clock()
    if (
        stop.is_set()
        or not job["issued_at"] - 30 <= now.timestamp() < job["expires_at"]
        or (result is not None and result.observed_at_ms > int(now.timestamp() * 1000))
    ):
        return False
    client.credential.assert_active(now=now)
    binding = {
        field: job["target"][field]
        for field in ("deployment_instance_id", "deployment_spec_id", "deployment_spec_digest")
    }
    body = {
        "schema_version": 1,
        "read_id": job["read_id"],
        **binding,
        "observation": asdict(result) if result is not None else None,
        **({"execution_offline": offline} if offline is not None else {}),
    }
    if fence is not None and offline is not None and lease is not None:
        _record(verifier, job, body)
        fence.confirm(lease["held_until"])
        if stop.is_set() or clock().timestamp() >= job["expires_at"]:
            return False
    reply = client.post(
        ANSWER,
        body,
        correlation_id=UUID(job["read_id"]) if offline is not None else uuid4(),
        **binding,
    )
    _require(reply == {"schema_version": 1, "read_id": job["read_id"]})
    return result is not None
