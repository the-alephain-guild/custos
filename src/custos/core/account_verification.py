"""Background account checks for a configured Runner. No order or withdrawal API.

The probe executor hands off the last independent CONTROL confirmation and the
two signed envelopes. A retry keeps the exact same availability document, but
uses a fresh machine request. A renewal never submits a new probe.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import structlog

from custos.core import account_violations as incidents
from custos.core.credential_availability import (
    SCHEMA,
    RegisteredCapability,
    availability_preimage,
    verify_availability_bundle,
)
from custos.core.credential_resolver import CredentialVaultV1
from custos.core.machine_credential_vault import MachineCredentialHttpClient
from custos.core.managed_venue_key import ManagedVenueKey
from custos.core.order_probe_evidence import ConfirmedProbe, ProbeKey, _time, verify_probe_pair
from custos.core.readiness import AccountVerificationHealth
from custos.core.utc_time import render_utc, utc_timestamp_key
from custos.core.venue_proxy import venue_proxy_from_environment
from custos.engines.nautilus.binance_account_reader import BinanceAccountReader
from custos.engines.nautilus.binance_key_restrictions import (
    BinanceKeyRestrictionsError,
    BinanceKeyRestrictionsReader,
    judge_key_restrictions,
)
from custos.engines.nautilus.binance_rest import BinanceRestClient, RestLimits

_PATH = "/api/v1/runner/account-verifications"
_log = structlog.get_logger(__name__)


@dataclass(frozen=True, repr=False)
class CompletedProbe:
    expected: ConfirmedProbe
    approval: dict[str, Any]
    receipt: dict[str, Any]


def _db(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path, timeout=3)
    db.execute("""CREATE TABLE IF NOT EXISTS current_probe (
        id INTEGER PRIMARY KEY CHECK(id=1), pair TEXT NOT NULL, signed_at TEXT NOT NULL,
        verification TEXT, delivered INTEGER NOT NULL DEFAULT 0
    )""")
    incidents.setup(db)
    return db


def _still_latest(db: sqlite3.Connection, expected: ConfirmedProbe) -> bool:
    """A later attempt supersedes the last success, including while under review."""
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='order_probe_execution'"
    ).fetchone():
        return True
    row = db.execute(
        "SELECT binding,closed FROM order_probe_execution ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    return row is None or (
        row[1] is not None
        and json.loads(row[0]) == asdict(expected)
        and json.loads(row[1]).get("disposition") == "closed_passed"
    )


class _ExpiredProbe(ValueError):
    """An authenticated probe has reached its normal renewal deadline."""


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("account verification unavailable")


@dataclass(frozen=True, repr=False)
class AccountVerifier:
    database: Path
    control: ProbeKey
    registered: RegisteredCapability
    client: MachineCredentialHttpClient
    vault: CredentialVaultV1
    scope_id: UUID
    symbol: str
    key_valid_from: str | None = None
    health: AccountVerificationHealth = field(
        default_factory=AccountVerificationHealth, init=False, compare=False, repr=False
    )

    def require_control_key(self, key_id: str, public_key: bytes) -> None:
        """An approval and the resulting deployment use the same platform signer."""
        _require(self.control.key_id == key_id and self.control.public_key == public_key)

    def require_identity(self, expected: ConfirmedProbe, now: datetime) -> None:
        identity = self.client.credential
        identity.assert_active(now=now)
        _require(
            identity.tenant_id == expected.tenant_id
            and str(identity.runner_id) == expected.runner_id
            and expected.credential_scope_id == str(self.scope_id)
            and identity.machine_key_id == self.registered.key.key_id
            and identity.public_key_bytes == self.registered.key.public_key
        )

    def _verify(self, probe: CompletedProbe, now: datetime) -> datetime:
        self.require_identity(probe.expected, now)
        signed_at = verify_probe_pair(
            probe.approval,
            probe.receipt,
            expected=probe.expected,
            control=self.control,
            runner=self.registered.key,
            now=now,
            expected_instrument=f"{self.symbol}-PERP.BINANCE",
        )
        if now >= signed_at + timedelta(days=7):
            raise _ExpiredProbe("account verification unavailable")
        return signed_at

    def record_completed_probe(self, probe: CompletedProbe, *, now: datetime) -> None:
        """Internal handoff after the one-shot probe. No human file transfer."""
        signed_at = self._verify(probe, now)
        pair = json.dumps(asdict(probe), sort_keys=True, separators=(",", ":"))
        with closing(_db(self.database)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            last = db.execute("SELECT pair,signed_at FROM current_probe").fetchone()
            if last:
                if last[0] == pair:
                    return
                _require(_time(last[1]) < signed_at)
            db.execute(
                "INSERT OR REPLACE INTO current_probe(id,pair,signed_at) VALUES(1,?,?)",
                (pair, render_utc(signed_at)),
            )

    def probe_candidate(self, now: datetime) -> tuple[str, str]:
        """Local preflight for a new account. This cannot mint an availability document."""
        identity = self.client.credential
        identity.assert_active(now=now)
        _require(
            identity.machine_key_id == self.registered.key.key_id
            and identity.public_key_bytes == self.registered.key.public_key
        )
        self.client.verify_active(require_live=True)
        with closing(_db(self.database)) as db, db:
            incidents.drain(db, self.client, self.scope_id, now)
        return self._read_account(None, now)

    def _read_account(self, expected: ConfirmedProbe | None, now: datetime) -> tuple[str, str]:
        managed = self.vault if isinstance(self.vault, ManagedVenueKey) else None
        credential = (
            managed.candidate()
            if expected is None and managed
            else self.vault.decrypt(str(self.scope_id))
        )
        digest = credential.get("scope_digest")
        _require(
            isinstance(digest, str)
            and len(digest) == 64
            and all(c in "0123456789abcdef" for c in digest)
            and (expected is None or digest == expected.credential_scope_digest)
            and credential.get("permission_scope") == "trade_no_withdraw"
        )
        proxy = venue_proxy_from_environment(os.environ)
        client = BinanceRestClient(
            trading_mode="live",
            credential=credential,
            proxy=proxy,
            limits=RestLimits(connect_secs=3, read_secs=5, total_secs=5, receive_window_ms=5000),
        )
        reader = BinanceAccountReader(client.reads(), whole_secs=30)
        clock = reader.clock().value
        _require(
            abs(clock.server_ms - int(now.timestamp()) * 1000 - now.microsecond // 1000) <= 30000
        )
        try:
            permissions = BinanceKeyRestrictionsReader(credential, proxy=proxy).read()
        except BinanceKeyRestrictionsError as exc:
            if exc.violation:
                raise incidents.AccountViolation(exc.code.value) from None
            raise
        judgement = judge_key_restrictions(permissions)
        if not judgement.accepted:
            raise incidents.AccountViolation(judgement.violations[0].code.value)
        uid = reader.account_uid().value
        _require(type(uid) is int and 0 < uid < 2**53)
        if expected is not None and str(uid) != expected.binance_uid:
            raise incidents.AccountViolation("binance_uid_mismatch")
        minimum = reader.perpetual_minimum_notional(self.symbol).value
        snapshot = reader.account([self.symbol]).value
        if snapshot.multi_assets_margin is True or snapshot.dual_side_position is True:
            raise incidents.AccountViolation("binance_account_mode_changed")
        _require(snapshot.multi_assets_margin is False and snapshot.dual_side_position is False)
        _require(len(snapshot.settings) == 1)
        settings = snapshot.settings[0]
        _require(settings.symbol == self.symbol)
        if settings.margin_type != "ISOLATED" or settings.leverage != 3:
            raise incidents.AccountViolation("binance_symbol_settings_changed")
        usdt = [balance for code, balance in snapshot.assets if code == "USDT"]
        _require(
            len(usdt) == 1
            and usdt[0].is_finite()
            and usdt[0] >= minimum > 0
            and all(balance == 0 for code, balance in snapshot.assets if code != "USDT")
        )

        if expected is None:
            _require(not snapshot.positions and not snapshot.open_orders)
            if managed:
                managed.confirm(credential)
        return str(uid), digest

    def _issue(self, expected: ConfirmedProbe, now: datetime, deadline: datetime) -> dict[str, Any]:
        doc = {
            "schema_version": SCHEMA,
            "availability_receipt_id": str(uuid4()),
            "tenant_id": expected.tenant_id,
            "runner_id": expected.runner_id,
            "capability_version_id": self.registered.version_id,
            "capability_version": self.registered.version,
            "capability_manifest_digest": self.registered.manifest_digest,
            "key_id": self.registered.key.key_id,
            "credential_scope_id": expected.credential_scope_id,
            "credential_scope_digest": expected.credential_scope_digest,
            "scope_kind": "live_non_withdraw",
            "execution_channel": "live_venue",
            "engine_binding_id": self.registered.engine_binding_id,
            "issued_at": render_utc(now),
            "expires_at": render_utc(
                min(
                    now + timedelta(hours=24),
                    deadline,
                    self.client.credential.credential_valid_until,
                )
            ),
        }
        return {
            "document": doc,
            "signature_base64": self.client.credential.sign(availability_preimage(doc)),
        }

    def _key_active_at(self, instant: str) -> bool:
        return self.key_valid_from is None or utc_timestamp_key(instant) >= utc_timestamp_key(
            self.key_valid_from
        )

    def _can_reuse_verification(
        self, probe: CompletedProbe, signed: dict[str, Any], now: datetime
    ) -> bool:
        """Authenticate a saved document before deciding whether to retry it."""
        doc = signed["document"]
        registered = self.registered
        previous = doc["capability_version_id"] != registered.version_id
        if previous:
            # A newly bound runner may still hold the unbound session's signed
            # document. The old version fields are only for authenticating it
            # with the same key and engine. They can never authorize a retry.
            version = doc["capability_version"]
            _require(type(version) is int and 0 < version < registered.version)
            registered = replace(
                registered,
                version_id=doc["capability_version_id"],
                version=version,
                manifest_digest=doc["capability_manifest_digest"],
            )
        verify_availability_bundle(
            approval=probe.approval,
            receipt=probe.receipt,
            availability=signed,
            expected=probe.expected,
            control=self.control,
            registered=registered,
            now=now,
        )
        # A pending document from a slower clock can never satisfy the platform's
        # key start time, even after the local clock catches up.
        return not previous and self._key_active_at(doc["issued_at"])

    def refresh(self, *, now: datetime) -> str:
        with closing(_db(self.database)) as db, db:
            blocked_at = incidents.drain(db, self.client, self.scope_id, now)
            row = db.execute("SELECT pair,verification,delivered FROM current_probe").fetchone()
            if not row:
                return "awaiting_probe"
            pair, raw, delivered = row
            fields = json.loads(pair)
            probe = CompletedProbe(
                ConfirmedProbe(**fields["expected"]), fields["approval"], fields["receipt"]
            )
            if not _still_latest(db, probe.expected):
                return "awaiting_probe"
            signed_at = self._verify(probe, now)
            if blocked_at is not None and signed_at <= blocked_at:
                return "awaiting_probe"
            deadline = signed_at + timedelta(days=7)
            current = False
            signed = json.loads(raw) if raw else None
            if signed and _time(signed["document"]["expires_at"]) > now:
                if not self._can_reuse_verification(probe, signed, now):
                    signed = None
                elif delivered and (
                    _time(signed["document"]["expires_at"]) > now + timedelta(hours=1)
                    or _time(signed["document"]["expires_at"])
                    >= min(deadline, self.client.credential.credential_valid_until)
                ):
                    current = True
                    last = db.execute(
                        "SELECT checked_at FROM account_last_check WHERE approval=?",
                        (probe.expected.approval_id,),
                    ).fetchone()
                    if last and now - timedelta(hours=1) < _time(last[0]) <= now:
                        return "current"
            # Do not even open the venue vault for an inactive or paper-only machine.
            self.client.verify_active(require_live=True)
            try:
                self._read_account(probe.expected, now)
            except incidents.AccountViolation as exc:
                incidents.enqueue(db, probe.expected, now, str(exc))
                incidents.drain(db, self.client, self.scope_id, now)
                return "awaiting_probe"
            db.execute("BEGIN IMMEDIATE")
            _require(
                db.execute("SELECT pair,verification,delivered FROM current_probe").fetchone()
                == row
            )
            if not _still_latest(db, probe.expected):
                return "awaiting_probe"
            db.execute(
                "INSERT OR REPLACE INTO account_last_check VALUES(1,?,?)",
                (probe.expected.approval_id, render_utc(now)),
            )
            if current:
                return "current"
            if not signed or delivered or _time(signed["document"]["expires_at"]) <= now:
                # Still read and report violations while the local clock lags.
                _require(self._key_active_at(render_utc(now)))
                signed = self._issue(probe.expected, now, deadline)
                verify_availability_bundle(
                    approval=probe.approval,
                    receipt=probe.receipt,
                    availability=signed,
                    expected=probe.expected,
                    control=self.control,
                    registered=self.registered,
                    now=now,
                )
                raw = json.dumps(signed, sort_keys=True)
                db.execute(
                    "UPDATE current_probe SET verification=?, delivered=0 WHERE id=1", (raw,)
                )
            db.commit()
            # Persist before sending. A lost answer must not mint a different id.
            db.execute("BEGIN IMMEDIATE")
            _require(
                db.execute("SELECT pair,verification FROM current_probe").fetchone() == (pair, raw)
            )
            if not _still_latest(db, probe.expected):
                return "awaiting_probe"
            answer = self.client.post(_PATH, signed, correlation_id=uuid4())
            _require(
                answer == {"account_verification_id": signed["document"]["availability_receipt_id"]}
            )
            db.execute("UPDATE current_probe SET delivered=1 WHERE id=1")
            return "published"

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                result = await asyncio.to_thread(self.refresh, now=datetime.now(UTC))
                self.health.record("current" if result == "published" else result)
            except _ExpiredProbe:
                self.health.record("probe_expired")
            except Exception:
                # A venue error can include private request parameters.
                self.health.failed()
                _log.warning("account_verification_unavailable")
            try:
                await asyncio.wait_for(stop.wait(), timeout=60)
            except TimeoutError:
                pass


def configured_verifier(
    *,
    directory: Path,
    client: MachineCredentialHttpClient,
    vault: CredentialVaultV1,
    capability: Any,
) -> AccountVerifier:
    """Deployment settings are separate from probe messages. No key supplied by a probe is trusted."""
    identity = client.credential
    control = ProbeKey(
        os.environ["CUSTOS_PROBE_CONTROL_KEY_ID"],
        base64.b64decode(os.environ["CUSTOS_PROBE_CONTROL_PUBLIC_KEY"], validate=True),
    )
    _require(
        len(control.public_key) == 32
        and bool(control.key_id)
        and control.public_key != identity.public_key_bytes
        and capability.tenant_id == identity.tenant_id
        and capability.runner_id == identity.runner_id
        and capability.key_id == identity.machine_key_id
        and capability.binding_status == "validated"
        and directory.is_absolute()
        and directory.is_dir()
        and directory.stat().st_uid == os.geteuid()
        and not directory.is_symlink()
        and directory.stat().st_mode & 0o077 == 0
    )
    registered = RegisteredCapability(
        str(capability.capability_version_id),
        capability.capability_version,
        capability.manifest_digest,
        str(UUID(os.environ["CUSTOS_ACCOUNT_ENGINE_BINDING_ID"])),
        ProbeKey(identity.machine_key_id, identity.public_key_bytes),
    )
    symbol = os.environ["CUSTOS_ACCOUNT_SYMBOL"]
    _require(symbol.isascii() and symbol.isalnum() and symbol.endswith("USDT") and symbol.isupper())
    database = directory / "account-verification.sqlite3"
    scope = UUID(os.environ["CUSTOS_ACCOUNT_SCOPE_ID"])
    return AccountVerifier(
        database,
        control,
        registered,
        client,
        ManagedVenueKey(vault, database, identity.tenant_id, str(identity.runner_id), str(scope)),
        scope,
        symbol,
        key_valid_from=capability.valid_from,
    )
