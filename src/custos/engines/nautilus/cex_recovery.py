"""Recover one flat CEX execution scope from a pinned SQLite store and venue reads."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID, uuid4, uuid5

from custos.core.execution_history import (
    ExecutionHistoryBatch,
    ExecutionHistoryRun,
    append_history_observation,
    install_history_producer_schema,
    observed_time_ns,
    read_history,
    register_history_observer,
)
from custos.core.local_runtime_state import RuntimeStoreIdentity
from custos.core.runner_fact_producer import VenueLedgerEvidence
from custos.core.runtime_authority import RuntimeStorageUnavailable
from custos.core.utc_time import normalize_utc_timestamp, utc_timestamp_key
from custos.engines.nautilus.external_target_flat_observation import VenueFlatObservation

_CONNECTORS = {"okx_perpetual": "OKX", "binance_perpetual": "BINANCE"}
_HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
_CLIENT_ORDER = re.compile(r"[A-Za-z0-9_./:-]{1,36}")
_OKX_CLIENT_ORDER = re.compile(r"[A-Za-z0-9]{1,32}")
_DECIMAL = re.compile(r"-?[0-9]{1,80}(?:\.[0-9]{1,80})?(?:[Ee][+-]?[0-9]{1,3})?")
_NAMESPACE = UUID("0a73b3a4-49b6-4bda-a701-16bcc61088a0")
_COMPLETE_SECTIONS = ("balances_complete", "positions_complete", "fills_complete", "fees_complete")
_MAX_RECOVERY_LOOKBACK = timedelta(days=89)
# The venue can post a bill after the interval it belongs to was read.
_FUNDING_REREAD = timedelta(days=1)


class CexRecoveryError(RuntimeStorageUnavailable):
    """The store or observed venue evidence cannot substantiate recovery."""


def recovery_credential_digest(origin: str, mode: str, api_key: str) -> str:
    """Bind recovery to the same authorized credential without retaining it."""
    return hashlib.sha256(
        json.dumps(["cex-recovery-v1", origin, mode, api_key]).encode()
    ).hexdigest()


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise CexRecoveryError("recovery time is not UTC")
    return value


def _venue_arm_time(armed_at: datetime) -> datetime:
    # Venue order and fill times identify milliseconds, including the millisecond of dispatch.
    return armed_at.replace(microsecond=armed_at.microsecond // 1000 * 1000)


def _identity_token(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,128}", value):
        raise CexRecoveryError("invalid venue identity token")
    return value


def _decimal_text(value: Any) -> str:
    if not isinstance(value, str) or not _DECIMAL.fullmatch(value):
        raise CexRecoveryError("recovery amount must be a bounded decimal string")
    amount = Decimal(value)
    if amount.adjusted() > 79 or amount.as_tuple().exponent < -80:
        raise CexRecoveryError("recovery amount is outside supported precision")
    if not amount:
        return "0"
    value = format(amount, "f")
    if "." in value:
        value = value.rstrip("0").rstrip(".")
    return value


@dataclass(frozen=True)
class CexRecoveryScope:
    connector: str
    mode: str
    pair: str
    credential_digest: str

    def __post_init__(self) -> None:
        if (
            self.connector not in _CONNECTORS
            or self.mode not in {"testnet", "live"}
            or not re.fullmatch(r"[A-Z0-9]{2,12}-USDT", self.pair)
            or not _HEX_DIGEST.fullmatch(self.credential_digest)
        ):
            raise CexRecoveryError("invalid CEX recovery scope")

    @property
    def instrument(self) -> str:
        if self.connector == "okx_perpetual":
            return self.pair + "-SWAP.OKX"
        return self.pair.replace("-", "") + "-PERP.BINANCE"


@dataclass(frozen=True)
class CexTerminalOrder:
    client_order_id: str
    venue_order_id: str
    filled_quantity: Decimal
    updated_at: datetime

    def __post_init__(self) -> None:
        if not _CLIENT_ORDER.fullmatch(self.client_order_id):
            raise CexRecoveryError("terminal order has an invalid client identity")
        _identity_token(self.venue_order_id)
        _utc(self.updated_at)
        if (
            not isinstance(self.filled_quantity, Decimal)
            or not self.filled_quantity.is_finite()
            or self.filled_quantity < 0
            or self.filled_quantity.adjusted() > 79
            or self.filled_quantity.as_tuple().exponent < -80
        ):
            raise CexRecoveryError("terminal order has an invalid quantity")


class CexRecoverySource(Protocol):
    @property
    def recovery_connector(self) -> str: ...
    @property
    def recovery_mode(self) -> str: ...
    @property
    def recovery_credential(self) -> str: ...

    async def observe_recovery_flat(self, *, connector: str, pair: str) -> VenueFlatObservation: ...
    async def collect(
        self, coverage_from: datetime, closed_at: datetime
    ) -> VenueLedgerEvidence: ...
    async def recovery_order(self, pair: str, client_order_id: str) -> CexTerminalOrder | None: ...


@dataclass(frozen=True)
class CexRecoveryStatus:
    """Evidence through a historical cutoff. Startup must obtain a fresh reconciliation."""

    covered_through: datetime
    execution_reconciled: bool
    venue_reported_cash_flows_complete: bool
    pending_orders: int
    wallet_movement_count: int | None = None
    funding_covered_through: datetime | None = None
    funding_movement_count: int | None = None


@dataclass(frozen=True)
class CexFundingWindow:
    """Raw funding-wallet changes; neither classified nor proof of complete cash flows."""

    source_profile: str
    custody_scope: str
    content_digest: str
    movements: tuple[Mapping[str, Any], ...]


class CexFundingSource(CexRecoverySource, Protocol):
    async def collect_recovery_funding(
        self, start: datetime, end: datetime
    ) -> CexFundingWindow: ...


@dataclass(frozen=True)
class CexFundingCoverage:
    origin: datetime
    covered_through: datetime | None


@dataclass(frozen=True)
class _Attempt:
    revision: int
    generation: int
    start: datetime
    pending: tuple[tuple[str, datetime], ...]


def _scope_document(scope: CexRecoveryScope) -> str:
    return json.dumps(asdict(scope), sort_keys=True, separators=(",", ":"))


class CexRecoveryStore:
    """Persist execution evidence without granting a lease or authorizing a venue write."""

    def __init__(
        self,
        path: Path,
        scope: CexRecoveryScope,
        expected: RuntimeStoreIdentity,
        *,
        observer: bool = False,
    ) -> None:
        self.path = path.absolute()
        self.scope = scope
        self._expected = expected
        self._observer = observer
        self._physical = self._file_identity()

    def _file_identity(self) -> tuple[int, int]:
        if not self.path.is_file() or self.path.resolve() != self.path:
            raise CexRecoveryError("registered CEX recovery store is missing or replaced")
        info = self.path.stat()
        return info.st_dev, info.st_ino

    @classmethod
    def initialize(
        cls,
        path: Path,
        *,
        scope: CexRecoveryScope,
        run: ExecutionHistoryRun,
        authorization_digest: str,
        authorization_epoch: int,
        coverage_from: datetime,
    ) -> CexRecoveryStore:
        if (
            run.connector != scope.connector
            or run.mode != scope.mode
            or not (
                run.origin == "operator_permit"
                or (
                    run.origin == "offline_unsigned"
                    and run.mode == "testnet"
                    and run.strategy_digest is None
                )
            )
            or not _HEX_DIGEST.fullmatch(authorization_digest)
            or type(authorization_epoch) is not int
            or not 1 <= authorization_epoch <= 2**63 - 1
        ):
            raise CexRecoveryError("execution history differs from the CEX recovery scope")
        start = normalize_utc_timestamp(_utc(coverage_from))
        path = path.absolute()
        if path.parent.resolve(strict=True) != path.parent:
            raise CexRecoveryError("CEX recovery path is not canonical")
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(descriptor)
        identity = RuntimeStoreIdentity(uuid4(), 0)
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("BEGIN IMMEDIATE")
            install_history_producer_schema(connection)
            register_history_observer(connection, run)
            connection.execute("""CREATE TABLE cex_recovery (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                store_id TEXT NOT NULL, scope TEXT NOT NULL, run TEXT NOT NULL,
                authorization_digest TEXT NOT NULL, authorization_epoch INTEGER NOT NULL,
                covered_through TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision>=0),
                generation INTEGER NOT NULL CHECK(generation>=0),
                reconciled INTEGER NOT NULL CHECK(reconciled IN (0,1)),
                cash_complete INTEGER NOT NULL CHECK(cash_complete IN (0,1))
            )""")
            connection.execute("""CREATE TABLE cex_intent (
                client_order_id TEXT PRIMARY KEY, armed_at TEXT NOT NULL,
                venue_order_id TEXT UNIQUE, filled_quantity TEXT,
                CHECK ((venue_order_id IS NULL) = (filled_quantity IS NULL))
            )""")
            connection.execute(
                "INSERT INTO cex_recovery VALUES (1,?,?,?,?,?,?,0,0,0,0)",
                (
                    str(identity.store_id),
                    _scope_document(scope),
                    run.canonical_json(),
                    authorization_digest,
                    authorization_epoch,
                    start,
                ),
            )
        parent = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
        return cls.open(
            path, scope=scope, expected=identity, observer=run.origin == "offline_unsigned"
        )

    @classmethod
    def open(
        cls,
        path: Path,
        *,
        scope: CexRecoveryScope,
        expected: RuntimeStoreIdentity,
        observer: bool = False,
    ) -> CexRecoveryStore:
        store = cls(path, scope, expected, observer=observer)
        store.identity()
        return store

    @contextmanager
    def _transaction(
        self, *, write: bool = False
    ) -> Iterator[tuple[sqlite3.Connection, sqlite3.Row]]:
        if self._file_identity() != self._physical:
            raise CexRecoveryError("registered CEX recovery store is missing or replaced")
        try:
            with (
                closing(
                    sqlite3.connect(
                        self.path.as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True
                    )
                ) as connection,
                connection,
            ):
                connection.row_factory = sqlite3.Row
                if write:
                    connection.execute("PRAGMA synchronous=FULL")
                    connection.execute("PRAGMA foreign_keys=ON")
                connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                row = connection.execute("SELECT * FROM cex_recovery WHERE singleton=1").fetchone()
                if (
                    row is None
                    or row["store_id"] != str(self._expected.store_id)
                    or row["scope"] != _scope_document(self.scope)
                    or row["revision"] < self._expected.sequence
                ):
                    raise CexRecoveryError("CEX recovery store or covered revision differs")
                if (
                    ExecutionHistoryRun.from_json(row["run"]).origin == "offline_unsigned"
                ) != self._observer:
                    raise CexRecoveryError("CEX recovery store authority differs")
                yield connection, row
                if self._file_identity() != self._physical:
                    raise CexRecoveryError(
                        "registered CEX recovery store changed during the transaction"
                    )
                revision = connection.execute(
                    "SELECT revision FROM cex_recovery WHERE singleton=1"
                ).fetchone()[0]
                connection.commit()
                self._expected = RuntimeStoreIdentity(
                    self._expected.store_id, max(self._expected.sequence, revision)
                )
        except sqlite3.Error as exc:
            raise CexRecoveryError("CEX recovery transaction failed") from exc

    def identity(self) -> RuntimeStoreIdentity:
        with self._transaction() as (_, row):
            return RuntimeStoreIdentity(self._expected.store_id, row["revision"])

    def status(self) -> CexRecoveryStatus:
        with self._transaction() as (connection, row):
            return _status(connection, row)

    def history(self) -> ExecutionHistoryBatch:
        with self._transaction() as (connection, row):
            run = ExecutionHistoryRun.from_json(row["run"])
            return read_history(connection, run.run_id, after=0, limit=1000)

    def arm_intent(self, client_order_id: str, armed_at: datetime) -> bool:
        """Record intent before a caller's dispatch; an existing ID is never a new attempt."""
        identity = _OKX_CLIENT_ORDER if self.scope.connector == "okx_perpetual" else _CLIENT_ORDER
        if not identity.fullmatch(client_order_id):
            raise CexRecoveryError("CEX client order identity is invalid")
        stamp = normalize_utc_timestamp(_utc(armed_at))
        with self._transaction(write=True) as (connection, row):
            if ExecutionHistoryRun.from_json(row["run"]).origin != "operator_permit":
                raise CexRecoveryError("CEX observation store cannot record a dispatch intent")
            existing = connection.execute(
                "SELECT armed_at FROM cex_intent WHERE client_order_id=?", (client_order_id,)
            ).fetchone()
            if existing is not None:
                if existing[0] != stamp:
                    raise CexRecoveryError("CEX order intent identity conflicts")
                return False
            if not row["reconciled"] or armed_at < datetime.fromisoformat(row["covered_through"]):
                raise CexRecoveryError("CEX order intent requires a reconciled starting boundary")
            connection.execute(
                "INSERT INTO cex_intent VALUES (?,?,NULL,NULL)", (client_order_id, stamp)
            )
            _append(
                connection,
                row,
                "cex_order_intent",
                client_order_id,
                {"client_order_id": client_order_id, "armed_at": stamp},
                stamp,
            )
            connection.execute("UPDATE cex_recovery SET revision=revision+1 WHERE singleton=1")
            return True

    def _begin(self) -> _Attempt:
        with self._transaction(write=True) as (connection, row):
            connection.execute(
                "UPDATE cex_recovery SET revision=revision+1,generation=generation+1,"
                "reconciled=0,cash_complete=0 WHERE singleton=1"
            )
            pending = connection.execute(
                "SELECT client_order_id,armed_at FROM cex_intent WHERE venue_order_id IS NULL "
                "ORDER BY client_order_id"
            ).fetchall()
            return _Attempt(
                row["revision"] + 1,
                row["generation"] + 1,
                datetime.fromisoformat(row["covered_through"]),
                tuple((item[0], datetime.fromisoformat(item[1])) for item in pending),
            )

    def _commit(
        self,
        attempt: _Attempt,
        cutoff: datetime,
        terminal_observed_at: datetime,
        orders: list[CexTerminalOrder],
        evidence: VenueLedgerEvidence,
        fills: list[dict[str, str]],
    ) -> CexRecoveryStatus:
        stamp = normalize_utc_timestamp(cutoff)
        cash_complete = evidence.completeness.get("cash_flows_complete") is True
        with self._transaction(write=True) as (connection, row):
            if row["revision"] != attempt.revision or row["generation"] != attempt.generation:
                raise CexRecoveryError("CEX recovery observations were superseded")
            for fill in fills:
                key = json.dumps(
                    [fill["instrument"], fill["venue_order_id"], fill["venue_trade_id"]]
                )
                _append(connection, row, "execution_fill", key, fill, fill["occurred_at"])
            for order in orders:
                updated = connection.execute(
                    "UPDATE cex_intent SET venue_order_id=?,filled_quantity=? "
                    "WHERE client_order_id=? AND venue_order_id IS NULL",
                    (
                        order.venue_order_id,
                        format(order.filled_quantity, "f"),
                        order.client_order_id,
                    ),
                ).rowcount
                if updated != 1:
                    raise CexRecoveryError("pending order changed during CEX recovery")
            for value in evidence.fees:
                at = normalize_utc_timestamp(value["occurred_at"])
                if (
                    not utc_timestamp_key(normalize_utc_timestamp(attempt.start))
                    <= utc_timestamp_key(at)
                    < utc_timestamp_key(stamp)
                ):
                    raise CexRecoveryError("venue fee escaped the recovery interval")
                fee = {key: _identity_token(value[key]) for key in ("fee_id", "kind", "currency")}
                fee.update(amount=_decimal_text(value["amount"]), occurred_at=at)
                _append(connection, row, "fee", fee["fee_id"], fee, at)
            wallet = None
            if evidence.wallet_ledger is not None:
                wallet = self._append_wallet_window(connection, row, attempt, cutoff, evidence)
            _append(
                connection,
                row,
                "cex_recovery_boundary",
                str(attempt.generation),
                {
                    "coverage_from": normalize_utc_timestamp(attempt.start),
                    "covered_through": stamp,
                    "venue_watermark": _identity_token(evidence.watermark),
                    "terminal_flat_observed_at": normalize_utc_timestamp(terminal_observed_at),
                    "balances": _balance_rows(evidence),
                    "venue_reported_cash_flows_complete": cash_complete,
                    **({"wallet_ledger": wallet} if wallet is not None else {}),
                    "terminal_orders": [
                        {
                            "client_order_id": order.client_order_id,
                            "venue_order_id": order.venue_order_id,
                            "filled_quantity": format(order.filled_quantity, "f"),
                            "updated_at": normalize_utc_timestamp(order.updated_at),
                        }
                        for order in orders
                    ],
                },
                stamp,
            )
            connection.execute(
                "UPDATE cex_recovery SET covered_through=?,reconciled=1,cash_complete=?,"
                "revision=revision+1 WHERE singleton=1",
                (stamp, int(cash_complete)),
            )
            return _status(
                connection,
                connection.execute("SELECT * FROM cex_recovery").fetchone(),
                wallet_movement_count=None if wallet is None else wallet["movement_count"],
            )

    def funding_coverage(self) -> CexFundingCoverage:
        with self._transaction() as (connection, row):
            return _funding_coverage(connection, row)

    def _commit_funding(
        self,
        coverage: CexFundingCoverage,
        reread_from: datetime,
        through: datetime,
        window: CexFundingWindow,
    ) -> int:
        if not _HEX_DIGEST.fullmatch(window.content_digest):
            raise CexRecoveryError("CEX funding window has no content digest")
        movements = _wallet_movements(window.movements, "funding", reread_from, through)
        stamp = normalize_utc_timestamp(through)
        with self._transaction(write=True) as (connection, row):
            if _funding_coverage(connection, row) != coverage:
                raise CexRecoveryError("CEX funding observations were superseded")
            before = _count(connection, "cex_funding_movement")
            for movement in movements:
                _append(
                    connection,
                    row,
                    "cex_funding_movement",
                    movement["venue_id"],
                    movement,
                    movement["occurred_at"],
                )
            _append(
                connection,
                row,
                "cex_funding_boundary",
                stamp,
                {
                    "coverage_from": normalize_utc_timestamp(
                        coverage.covered_through or coverage.origin
                    ),
                    "reread_from": normalize_utc_timestamp(reread_from),
                    "covered_through": stamp,
                    "source_profile": _identity_token(window.source_profile),
                    "custody_scope": _identity_token(window.custody_scope),
                    "content_digest": window.content_digest,
                    "movement_count": len(movements),
                },
                stamp,
            )
            connection.execute("UPDATE cex_recovery SET revision=revision+1 WHERE singleton=1")
            return _count(connection, "cex_funding_movement") - before

    def _append_wallet_window(self, connection, row, attempt, cutoff, evidence):
        window = evidence.wallet_ledger
        expected = "trading" if self.scope.connector == "okx_perpetual" else "usdm_futures"
        if window.wallet_type != expected:
            raise CexRecoveryError("CEX wallet ledger differs from the recovery scope")
        movements = _wallet_movements(window.movements, expected, attempt.start, cutoff)
        for movement in movements:
            _append(
                connection,
                row,
                "cex_wallet_movement",
                movement["venue_id"],
                movement,
                movement["occurred_at"],
            )
        return {
            "wallet_type": expected,
            "movement_count": len(movements),
            "watermark": _identity_token(window.watermark),
        }


def _status(
    connection: sqlite3.Connection, row: sqlite3.Row, *, wallet_movement_count: int | None = None
) -> CexRecoveryStatus:
    pending = connection.execute(
        "SELECT COUNT(*) FROM cex_intent WHERE venue_order_id IS NULL"
    ).fetchone()[0]
    return CexRecoveryStatus(
        datetime.fromisoformat(row["covered_through"]),
        bool(row["reconciled"]) and pending == 0,
        bool(row["cash_complete"]) and pending == 0,
        pending,
        wallet_movement_count,
    )


def _wallet_movements(
    values: Iterable[Mapping[str, Any]], wallet_type: str, start: datetime, end: datetime
) -> list[dict[str, str]]:
    first = utc_timestamp_key(normalize_utc_timestamp(start))
    last = utc_timestamp_key(normalize_utc_timestamp(end))
    unique: dict[str, dict[str, str]] = {}
    for value in values:
        at = normalize_utc_timestamp(value["occurred_at"])
        if not first <= utc_timestamp_key(at) < last:
            raise CexRecoveryError("CEX wallet movement escaped the recovery interval")
        movement = {
            key: _identity_token(value[key]) for key in ("venue_id", "venue_kind", "currency")
        }
        movement.update(
            wallet_type=wallet_type,
            occurred_at=at,
            amount_delta=_decimal_text(value["amount_delta"]),
        )
        if unique.setdefault(movement["venue_id"], movement) != movement:
            raise CexRecoveryError("CEX wallet movement has conflicting facts")
    return sorted(unique.values(), key=lambda item: (item["occurred_at"], item["venue_id"]))


def _count(connection: sqlite3.Connection, kind: str) -> int:
    return connection.execute(
        "SELECT COUNT(*) FROM execution_event WHERE kind=?", (kind,)
    ).fetchone()[0]


def _funding_coverage(connection: sqlite3.Connection, row: sqlite3.Row) -> CexFundingCoverage:
    first = connection.execute(
        "SELECT payload FROM execution_event WHERE kind='cex_recovery_boundary' "
        "ORDER BY sequence LIMIT 1"
    ).fetchone()
    latest = connection.execute(
        "SELECT payload FROM execution_event WHERE kind='cex_funding_boundary' "
        "ORDER BY sequence DESC LIMIT 1"
    ).fetchone()
    origin = row["covered_through"] if first is None else json.loads(first[0])["coverage_from"]
    return CexFundingCoverage(
        datetime.fromisoformat(origin),
        None
        if latest is None
        else datetime.fromisoformat(json.loads(latest[0])["covered_through"]),
    )


def _balance_rows(evidence: VenueLedgerEvidence) -> list[dict[str, str | None]]:
    balances = {}
    for row in evidence.balances:
        key = tuple(_identity_token(row[name]) for name in ("wallet_type", "asset", "currency"))
        sub_account = row.get("sub_account")
        if sub_account is not None:
            sub_account = _identity_token(sub_account)
        identity = (*key, sub_account or "")
        if identity in balances:
            raise CexRecoveryError("venue balance has conflicting identity")
        balances[identity] = {
            "wallet_type": key[0],
            "asset": key[1],
            "currency": key[2],
            "sub_account": sub_account,
            "total": _decimal_text(row["total"]),
            "available": _decimal_text(row["available"]),
        }
    return [balances[key] for key in sorted(balances)]


def _append(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
    kind: str,
    key: str,
    payload: Mapping[str, object],
    stamp: str,
) -> None:
    run = ExecutionHistoryRun.from_json(row["run"])
    append_history_observation(
        connection,
        run=run,
        event_id=str(uuid5(_NAMESPACE, json.dumps([str(run.run_id), kind, key]))),
        kind=kind,
        payload=payload,
        source_time_ns=observed_time_ns(stamp),
        authorization_digest=row["authorization_digest"],
        authorization_epoch=row["authorization_epoch"],
        process_generation=row["generation"],
    )


def _require_flat(
    snapshot: VenueFlatObservation, scope: CexRecoveryScope, now: datetime, age: timedelta
) -> None:
    if (
        snapshot.source != "venue_api"
        or snapshot.connector != scope.connector
        or snapshot.pair != scope.pair
        or snapshot.orders_complete is not True
        or snapshot.positions_complete is not True
        or type(snapshot.open_orders) is not int
        or snapshot.open_orders != 0
        or type(snapshot.open_positions) is not int
        or snapshot.open_positions != 0
        or not timedelta(0) <= _utc(now) - _utc(snapshot.observed_at) <= age
    ):
        raise CexRecoveryError("CEX recovery needs a fresh flat scope with no open orders")


def _match_fills(
    scope: CexRecoveryScope,
    orders: list[CexTerminalOrder],
    evidence: VenueLedgerEvidence,
    attempt: _Attempt,
    cutoff: datetime,
) -> list[dict[str, str]]:
    totals = {order.venue_order_id: Fraction(0) for order in orders}
    if len(totals) != len(orders):
        raise CexRecoveryError("venue order identity is ambiguous")
    armed = dict(attempt.pending)
    order_windows = {
        order.venue_order_id: (
            utc_timestamp_key(
                normalize_utc_timestamp(_venue_arm_time(armed[order.client_order_id]))
            ),
            utc_timestamp_key(normalize_utc_timestamp(order.updated_at)),
        )
        for order in orders
    }
    start_key = utc_timestamp_key(normalize_utc_timestamp(attempt.start))
    end_key = utc_timestamp_key(normalize_utc_timestamp(cutoff))
    unique: dict[str, dict[str, str]] = {}
    net = Fraction(0)
    for row in evidence.fills:
        fill = {
            key: _identity_token(row[key])
            for key in ("venue_trade_id", "venue_order_id", "instrument", "side", "currency")
        }
        fill.update({key: _decimal_text(row[key]) for key in ("quantity", "price", "fee")})
        fill["occurred_at"] = normalize_utc_timestamp(row["occurred_at"])
        fill["fee_currency"] = _identity_token(row.get("fee_currency", row["currency"]))
        quantity = Fraction(Decimal(fill["quantity"]))
        filled_at = utc_timestamp_key(fill["occurred_at"])
        window = order_windows.get(fill["venue_order_id"])
        if (
            fill["instrument"] != scope.instrument
            or fill["currency"] != "USDT"
            or window is None
            or fill["side"] not in {"buy", "sell"}
            or quantity <= 0
            or Decimal(fill["price"]) <= 0
            or not start_key <= filled_at < end_key
            or not window[0] <= filled_at <= window[1]
        ):
            raise CexRecoveryError("venue fill escaped its order, scope or recovery interval")
        previous = unique.get(fill["venue_trade_id"])
        if previous is not None:
            if previous != fill:
                raise CexRecoveryError("CEX venue fill has conflicting facts")
            continue
        unique[fill["venue_trade_id"]] = fill
        totals[fill["venue_order_id"]] += quantity
        net += quantity if fill["side"] == "buy" else -quantity
    if net != 0 or any(
        totals[order.venue_order_id] != Fraction(order.filled_quantity) for order in orders
    ):
        raise CexRecoveryError(
            "CEX fill history does not reconcile terminal quantities to a flat boundary"
        )
    return sorted(
        unique.values(),
        key=lambda fill: (utc_timestamp_key(fill["occurred_at"]), fill["venue_trade_id"]),
    )


async def reconcile_cex(
    store: CexRecoveryStore,
    source: CexRecoverySource,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    maximum_age: timedelta = timedelta(seconds=30),
    account_check: Callable[[], Awaitable[None]] | None = None,
    wallet_reader: Callable[[datetime, datetime], Awaitable[VenueLedgerEvidence]] | None = None,
) -> CexRecoveryStatus:
    """Reconcile a dedicated pair through read-only venue evidence, or leave recovery pending."""
    attempt = store._begin()
    scope = store.scope
    if (source.recovery_connector, source.recovery_mode, source.recovery_credential) != (
        scope.connector,
        scope.mode,
        scope.credential_digest,
    ):
        raise CexRecoveryError("CEX recovery reader differs from the registered scope")
    if account_check is not None:
        await account_check()
    first = await source.observe_recovery_flat(connector=scope.connector, pair=scope.pair)
    _require_flat(first, scope, now(), maximum_age)
    cutoff = first.observed_at
    if cutoff <= attempt.start:
        raise CexRecoveryError("CEX recovery coverage did not advance")
    if cutoff - attempt.start > _MAX_RECOVERY_LOOKBACK:
        raise CexRecoveryError("CEX recovery start exceeds supported venue history retention")
    reader = wallet_reader or source.collect
    evidence = await reader(attempt.start, cutoff)
    if (
        evidence.venue != _CONNECTORS[scope.connector]
        or evidence.source != "venue_api"
        or _utc(evidence.coverage_from) != attempt.start
        or _utc(evidence.observed_through) < cutoff
        or evidence.positions
        or (wallet_reader is not None and evidence.wallet_ledger is None)
        or any(evidence.completeness.get(key) is not True for key in _COMPLETE_SECTIONS)
    ):
        raise CexRecoveryError("CEX ledger has incomplete or mismatched recovery coverage")
    orders = []
    for client_id, armed_at in attempt.pending:
        order = await source.recovery_order(scope.pair, client_id)
        if (
            order is None
            or order.client_order_id != client_id
            or not _venue_arm_time(armed_at) <= order.updated_at < cutoff
        ):
            raise CexRecoveryError("CEX order has no covered terminal evidence")
        orders.append(order)
    fills = _match_fills(scope, orders, evidence, attempt, cutoff)
    last = await source.observe_recovery_flat(connector=scope.connector, pair=scope.pair)
    current = now()
    _require_flat(first, scope, current, maximum_age)
    _require_flat(last, scope, current, maximum_age)
    if last.observed_at < evidence.observed_through:
        raise CexRecoveryError("final CEX observation does not cover the ledger read")
    return store._commit(attempt, cutoff, last.observed_at, orders, evidence, fills)


async def reconcile_funding(
    store: CexRecoveryStore, source: CexFundingSource, *, through: datetime
) -> int:
    """Extend the funding wallet's own coverage and return the newly recorded changes.

    A read failure leaves the earlier coverage in place, so the next read starts there.
    """
    scope = store.scope
    if (source.recovery_connector, source.recovery_mode, source.recovery_credential) != (
        scope.connector,
        scope.mode,
        scope.credential_digest,
    ):
        raise CexRecoveryError("CEX funding reader differs from the registered scope")
    coverage = store.funding_coverage()
    covered = coverage.covered_through or coverage.origin
    if through <= covered:
        return 0
    reread_from = max(coverage.origin, covered - _FUNDING_REREAD)
    window = await source.collect_recovery_funding(reread_from, through)
    return store._commit_funding(coverage, reread_from, through, window)
