"""Persist the one-shot order boundary independently of venue and control transports.

This module has no exchange client. A process that lost a submission response
can only look up the recorded client order id, never submit it a second time.
"""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from custos.core.account_verification import AccountVerifier, CompletedProbe
from custos.core.order_probe_evidence import (
    ConfirmedProbe,
    _canonical,
    _confirmed_approval,
    _positive,
    _time,
    _uuid,
    _verified,
    verify_probe_pair,
)
from custos.core.order_probe_rehearsal import VenueSnapshot, allows_probe_order
from custos.core.utc_time import render_utc


class ProbeRefused(ValueError):
    """The order cannot be attempted under this confirmation."""


def _require(condition: bool) -> None:
    if not condition:
        raise ProbeRefused("probe authority, state or observation differs")


@dataclass(frozen=True, slots=True, repr=False)
class Proposal:
    venue: VenueSnapshot
    restrictions: object
    price: str
    quantity: str
    # Includes closed orders since approval, not just those still open.
    history_clear: bool
    account_flat: bool


@dataclass(frozen=True, slots=True, repr=False)
class Order:
    instrument: str
    side: str
    price: str
    quantity: str
    client_order_id: str
    deadline: datetime


@dataclass(frozen=True, slots=True, repr=False)
class OrderRead:
    client_order_id: str
    venue_order_id: str
    instrument: str
    binance_uid: str
    status: str
    filled_quantity: str
    # A resting read may defer expensive account and history queries until
    # after the cancel. A terminal read can never omit them.
    trade_count: int | None
    position_delta: str | None
    side: str
    price: str
    quantity: str
    order_type: str
    time_in_force: str


class ProbeVenue(Protocol):
    def observe(self, instrument: str, since: datetime, client_order_id: str) -> Proposal: ...
    def submit_post_only(self, order: Order) -> None: ...
    def lookup(self, instrument: str, client_order_id: str) -> OrderRead: ...
    def cancel(self, instrument: str, client_order_id: str) -> None: ...


class ProbeControl(Protocol):
    """Only authenticated replies from the control service belong at this boundary."""

    def started(self, body: bytes) -> dict[str, Any]: ...
    def stopped(self, body: bytes) -> dict[str, Any]: ...
    def close(self, body: bytes) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True, repr=False)
class Execution:
    expected: ConfirmedProbe
    authority: AccountVerifier
    clock: Callable[[], datetime]

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        # Never let recovery conclude that an order is absent in the gap
        # between committing the attempt and contacting the venue.
        directory = self.authority.database.parent
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            _require(info.st_uid == os.geteuid() and not info.st_mode & 0o077)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        path = self.authority.database
        _require(not path.is_symlink() and path.parent.stat().st_mode & 0o077 == 0)
        with closing(sqlite3.connect(path, timeout=3)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous = FULL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS order_probe_execution (
                approval_id TEXT PRIMARY KEY, execution_id TEXT NOT NULL UNIQUE,
                venue_uid TEXT NOT NULL, binding BLOB NOT NULL, approval BLOB NOT NULL,
                started BLOB NOT NULL, confirmation BLOB, attempt BLOB,
                resting_id TEXT, stopped BLOB, evidence BLOB, closed BLOB,
                CHECK ((attempt IS NULL) = (confirmation IS NULL)),
                CHECK (closed IS NULL OR (stopped IS NOT NULL AND evidence IS NOT NULL))
            )""")
            if not any(
                r[1] == "reviewed" for r in db.execute("PRAGMA table_info(order_probe_execution)")
            ):
                db.execute(
                    "ALTER TABLE order_probe_execution ADD COLUMN reviewed BLOB CHECK(reviewed IS NULL OR closed IS NULL)"
                )
                db.execute("DROP INDEX IF EXISTS one_pending_probe_per_account")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_pending_probe_per_account
                ON order_probe_execution(venue_uid) WHERE closed IS NULL AND reviewed IS NULL""")
            db.execute("""CREATE TABLE IF NOT EXISTS order_probe_observations (
                approval_id TEXT PRIMARY KEY REFERENCES order_probe_execution(approval_id),
                venue_time_check BLOB NOT NULL,
                review_notice BLOB,
                review_acknowledged INTEGER NOT NULL DEFAULT 0 CHECK (review_acknowledged IN (0,1))
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS order_probe_recovery (
                approval_id TEXT PRIMARY KEY REFERENCES order_probe_execution(approval_id),
                terminal INTEGER NOT NULL DEFAULT 0 CHECK(terminal IN (0,1)),
                stop_ack INTEGER NOT NULL DEFAULT 0 CHECK(stop_ack IN (0,1))
            )""")
            yield db

    def _record(self, db: sqlite3.Connection) -> sqlite3.Row:
        row = db.execute(
            "SELECT * FROM order_probe_execution WHERE approval_id=?",
            (self.expected.approval_id,),
        ).fetchone()
        _require(
            row is not None
            and row["binding"] == _canonical(asdict(self.expected))
            and row["reviewed"] is None
        )
        return row

    def _now(self) -> datetime:
        now = self.clock()
        _require(now.utcoffset() is not None)
        return now.astimezone(UTC)

    def _begin(
        self, approval: bytes, doc: dict[str, Any], venue_time_check: bytes | None
    ) -> tuple[bytes, bool] | None:
        e = self.expected
        with self._write() as db:
            now = self._now()
            self.authority.require_identity(e, now)
            _require(
                _time(doc["requested_at"]) <= _time(doc["approved_at"]) <= now
                and now + timedelta(seconds=30) <= _time(doc["expires_at"])
                and _time(doc["expires_at"]) <= _time(doc["approved_at"]) + timedelta(hours=2)
                and doc["instrument_id"] == f"{self.authority.symbol}-PERP.BINANCE"
            )
            start = _canonical(
                {
                    "schema_version": 1,
                    "approval_digest": e.approval_digest,
                    "approval_id": e.approval_id,
                    "execution_id": e.execution_id,
                    "client_order_id": doc["client_order_id"],
                    "started_at": render_utc(now),
                }
            )
            try:
                created = db.execute(
                    """INSERT INTO order_probe_execution
                    (approval_id, execution_id, venue_uid, binding, approval, started)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(approval_id) DO NOTHING""",
                    (
                        e.approval_id,
                        e.execution_id,
                        e.binance_uid,
                        _canonical(asdict(e)),
                        approval,
                        start,
                    ),
                )
            except sqlite3.IntegrityError:
                raise ProbeRefused(
                    "another probe already holds this account or execution"
                ) from None
            if venue_time_check is not None and created.rowcount == 1:
                db.execute(
                    "INSERT INTO order_probe_observations(approval_id,venue_time_check) VALUES(?,?)",
                    (e.approval_id, venue_time_check),
                )
            row = self._record(db)
            _require(row["approval"] == approval)
            if venue_time_check is not None:
                # Retrying must never attach a new clock to a pre-existing attempt.
                original = db.execute(
                    "SELECT venue_time_check FROM order_probe_observations WHERE approval_id=?",
                    (e.approval_id,),
                ).fetchone()
                _require(original is not None)
            if row["attempt"] is not None or row["stopped"] is not None:
                return None
            return row["started"], created.rowcount == 1

    def dispatch_once(
        self, approval: dict[str, Any], control: ProbeControl, venue: ProbeVenue
    ) -> bool:
        """Return true only for the caller that submitted. False requires reconciliation.

        A retry before the durable attempt replays the exact start request.
        Once the attempt commits, even an exception before a reply is ambiguous.
        """
        with self._exclusive():
            return self._dispatch(_canonical(approval), control, venue)

    def _dispatch(
        self,
        raw: bytes,
        control: ProbeControl,
        venue: ProbeVenue,
        venue_time_check: bytes | None = None,
        has_live_instance: Callable[[str], bool] | None = None,
    ) -> bool:
        envelope = json.loads(raw)
        doc = _confirmed_approval(envelope, self.authority.control, self.expected)
        prepared = self._begin(raw, doc, venue_time_check)
        if prepared is None:
            return False
        start, fresh = prepared
        self.authority.client.verify_active(require_live=True)
        reply = control.started(start)
        try:
            _require(
                isinstance(reply, dict)
                and reply.get("outcome") == "confirmed"
                and type(reply.get("replayed")) is bool
                and set(reply) == {"outcome", "replayed", "confirmation"}
            )
            if fresh and reply["replayed"]:
                # This database has no prior execution. A different host may already
                # have sent the order, even when the venue no longer lists it.
                self._stop("terminal_unknown", "0")
                return False
            confirmation = reply.get("confirmation")
            _require(
                isinstance(confirmation, dict)
                and set(confirmation)
                == {
                    "schema_version",
                    "confirmation_id",
                    "request_id",
                    "approval_id",
                    "execution_id",
                    "confirmed_at",
                    "approval_expires_at",
                    "local_deadline_at",
                }
            )
            confirmed_at = _time(confirmation["confirmed_at"])
            expiry = _time(doc["expires_at"])
            deadline = expiry - timedelta(seconds=30)
            _uuid(confirmation["confirmation_id"])
            _require(
                type(confirmation["schema_version"]) is int
                and confirmation["schema_version"] == 1
                and confirmation["approval_id"] == self.expected.approval_id
                and confirmation["execution_id"] == self.expected.execution_id
                and confirmation["request_id"] == doc["request_id"]
                and _time(confirmation["approval_expires_at"]) == expiry
                and _time(confirmation["local_deadline_at"]) == deadline
                and _time(json.loads(start)["started_at"])
                <= confirmed_at
                <= self._now()
                <= deadline
            )
        except (KeyError, TypeError, ValueError) as error:
            self._stop("local_rejected", "0", "start_not_confirmed")
            raise ProbeRefused("start was not confirmed in time") from error
        confirmation_bytes = _canonical(confirmation)
        try:
            observed = venue.observe(
                doc["instrument_id"], _time(doc["approved_at"]), doc["client_order_id"]
            )
        except (TimeoutError, OSError, ValueError):
            self._stop("local_rejected", "0", "venue_query_failed")
            raise
        now = self._now()
        self.authority.require_identity(self.expected, now)
        if confirmed_at > now or now > deadline:
            self._stop("local_rejected", "0", "local_deadline_passed")
            raise ProbeRefused("start window elapsed")
        if observed.history_clear is not True or observed.account_flat is not True:
            self._stop("local_rejected", "0", "existing_order_found")
            raise ProbeRefused("account is not clear")
        if not allows_probe_order(
            approval=envelope,
            control=self.authority.control,
            expected=self.expected,
            restrictions=observed.restrictions,
            venue=observed.venue,
            price=observed.price,
            quantity=observed.quantity,
            at=now,
        ):
            self._stop("local_rejected", "0", "approval_binding_mismatch")
            raise ProbeRefused("proposal or venue does not meet the approval")
        with self._write() as db:
            row = self._record(db)
            if row["attempt"] is not None or row["stopped"] is not None:
                return False
            _require(row["started"] == start and row["approval"] == raw)
            attempt = _canonical(
                {
                    "price": observed.price,
                    "quantity": observed.quantity,
                    "reserved_at": render_utc(now),
                }
            )
            db.execute(
                """UPDATE order_probe_execution SET confirmation=?,attempt=?
                          WHERE approval_id=?""",
                (confirmation_bytes, attempt, self.expected.approval_id),
            )
        # The account may have become active while waiting for start confirmation.
        if has_live_instance is not None:
            try:
                active = has_live_instance(self.expected.binance_uid)
            except (OSError, ValueError):
                self._stop("local_rejected", "0", "venue_query_failed")
                raise
            if active is not False:
                self._stop("local_rejected", "0", "live_instance_running")
                raise ProbeRefused("live instance may be active")
        # Recheck after the durable commit. A stalled fsync must not extend the window.
        if not now <= self._now() <= deadline:
            self._stop("local_rejected", "0", "local_deadline_passed")
            raise ProbeRefused("start window elapsed")
        venue.submit_post_only(
            Order(
                doc["instrument_id"],
                doc["side"],
                observed.price,
                observed.quantity,
                doc["client_order_id"],
                deadline,
            )
        )
        return True

    def _stop(
        self,
        result: str,
        filled: str,
        reason: str | None = None,
        *,
        observed_at: datetime | None = None,
    ) -> bytes:
        """Record before notifying. A later observation may not turn a refusal into a pass."""
        with self._write() as db:
            row = self._record(db)
            if row["stopped"] is not None:
                return row["stopped"]
            notice = _canonical(
                {
                    "schema_version": 1,
                    "approval_id": self.expected.approval_id,
                    "execution_id": self.expected.execution_id,
                    "result": result,
                    "local_reject_reason": reason,
                    "filled_quantity": filled,
                    "stopped_at": render_utc(observed_at or self._now()),
                }
            )
            db.execute(
                "UPDATE order_probe_execution SET stopped=? WHERE approval_id=?",
                (notice, self.expected.approval_id),
            )
            return notice

    def reconcile(self, venue: ProbeVenue) -> bytes:
        """Recover by the original id. Only a separate read can establish cancellation."""
        with self._exclusive():
            return self._reconcile(venue)

    def _terminal(self, read: OrderRead) -> None:
        # A successful cancel call is not a terminal observation. Preserve any
        # earlier refusal, even when a later retry observes a clean cancellation.
        if read.status not in ("canceled", "expired", "rejected", "filled"):
            return
        with self._write() as db:
            row = self._record(db)
            if row["resting_id"] not in (None, read.venue_order_id):
                return
            db.execute(
                """INSERT INTO order_probe_recovery(approval_id,terminal) VALUES(?,1)
                   ON CONFLICT(approval_id) DO UPDATE SET terminal=1""",
                (self.expected.approval_id,),
            )
            if row["stopped"] is None or read.filled_quantity == "0":
                return
            original = json.loads(row["stopped"])
            if (
                original["result"] == "filled"
                and original["filled_quantity"] == read.filled_quantity
            ):
                return
            original.update(
                result="filled",
                filled_quantity=read.filled_quantity,
                local_reject_reason=None,
                stopped_at=render_utc(self._now()),
            )
            db.execute(
                """UPDATE order_probe_observations SET review_notice=?
                   WHERE approval_id=? AND review_notice IS NULL""",
                (_canonical(original), self.expected.approval_id),
            )

    def _reconcile(self, venue: ProbeVenue) -> bytes:
        with self._write() as db:
            row = self._record(db)
            settled = db.execute(
                "SELECT terminal FROM order_probe_recovery WHERE approval_id=?",
                (self.expected.approval_id,),
            ).fetchone()
            if row["stopped"] is not None and settled and settled[0]:
                return row["stopped"]
        stopped = json.loads(row["stopped"]) if row["stopped"] else None
        if stopped and (
            row["attempt"] is None
            or stopped["result"] not in ("terminal_unknown", "cancel_failed", "filled")
        ):
            return row["stopped"]
        _require(row["attempt"] is not None)
        doc = _confirmed_approval(
            json.loads(row["approval"]), self.authority.control, self.expected
        )
        instrument, client_id = doc["instrument_id"], doc["client_order_id"]
        attempt = json.loads(row["attempt"])
        reserved = _time(attempt["reserved_at"])

        def lookup() -> OrderRead:
            read = venue.lookup(instrument, client_id)
            _require(
                read.instrument == instrument
                and read.client_order_id == client_id
                and read.binance_uid == self.expected.binance_uid
                and read.side == doc["side"]
                and read.order_type == "limit"
                and read.time_in_force == "GTX"
                and read.price == attempt["price"]
                and read.quantity == attempt["quantity"]
                and isinstance(read.venue_order_id, str)
                and bool(read.venue_order_id)
                and (
                    (
                        read.status == "open"
                        and read.trade_count is None
                        and read.position_delta is None
                    )
                    or (
                        type(read.trade_count) is int
                        and read.trade_count >= 0
                        and isinstance(read.position_delta, str)
                    )
                )
            )
            if read.filled_quantity != "0":
                _positive(read.filled_quantity)
            return read

        try:
            first = lookup()
        except (TimeoutError, OSError, ValueError):
            return self._stop("terminal_unknown", "0")
        if first.status != "open":
            self._terminal(first)
            if first.filled_quantity != "0":
                return self._stop("filled", first.filled_quantity)
            if first.status == "expired" and not first.trade_count and first.position_delta == "0":
                return self._stop("not_booked", "0")
            return self._stop("terminal_unknown", "0")

        with self._write() as db:
            prior = self._record(db)
            _require(prior["resting_id"] in (None, first.venue_order_id))
            db.execute(
                "UPDATE order_probe_execution SET resting_id=? WHERE approval_id=?",
                (first.venue_order_id, self.expected.approval_id),
            )
        # Do not keep a probe resting to collect more samples. Even if cancellation
        # times out, look up the original id before classifying the outcome.
        try:
            cancel_at = self._now()
            venue.cancel(instrument, client_id)
        except (TimeoutError, OSError):
            pass
        try:
            terminal = lookup()
            observed_at = self._now()
        except (TimeoutError, OSError, ValueError):
            return self._stop("terminal_unknown", first.filled_quantity)
        if first.venue_order_id != terminal.venue_order_id:
            return self._stop("terminal_unknown", first.filled_quantity)
        self._terminal(terminal)
        if terminal.status == "open":
            return self._stop("cancel_failed", terminal.filled_quantity)
        if first.filled_quantity != "0" or terminal.filled_quantity != "0":
            return self._stop(
                "filled",
                terminal.filled_quantity
                if terminal.filled_quantity != "0"
                else first.filled_quantity,
            )
        if (
            terminal.status != "canceled"
            or first.trade_count
            or terminal.trade_count
            or first.position_delta not in (None, "0")
            or terminal.position_delta != "0"
            or not timedelta() <= cancel_at - reserved <= timedelta(seconds=60)
            or not cancel_at <= observed_at <= reserved + timedelta(seconds=90)
        ):
            return self._stop("terminal_unknown", "0")
        return self._stop("passed", "0", observed_at=observed_at)

    def deliver(self, control: ProbeControl, receipt: dict[str, Any] | None = None) -> str:
        """Replay immutable evidence. Only a confirmed close can feed account verification."""
        with self._exclusive():
            return self._deliver(control, receipt)

    def _deliver(
        self,
        control: ProbeControl,
        receipt: dict[str, Any] | None,
        *,
        stop_reply: dict[str, Any] | None = None,
    ) -> str:
        with self._write() as db:
            row = self._record(db)
            if db.execute(
                "SELECT 1 FROM order_probe_observations WHERE approval_id=? AND review_notice IS NOT NULL",
                (self.expected.approval_id,),
            ).fetchone():
                return "review_required"
        _require(row["stopped"] is not None)
        stopped = json.loads(row["stopped"])
        e = self.expected
        if stopped["result"] != "passed":
            with self._write() as db:
                delivered = db.execute(
                    "SELECT stop_ack FROM order_probe_recovery WHERE approval_id=?",
                    (e.approval_id,),
                ).fetchone()
            if not delivered or not delivered[0]:
                reply = control.stopped(row["stopped"])
                if (
                    isinstance(reply, dict)
                    and reply.get("approval_id") == e.approval_id
                    and reply.get("execution_id") == e.execution_id
                    and reply.get("effect")
                    in (
                        "matched_confirmed_execution",
                        "unconfirmed_local_reject_recorded",
                        "unconfirmed_order_sent_moved_to_review",
                        "different_execution_id_moved_to_review",
                        "evidence_only_case_closed",
                        "replayed",
                    )
                ):
                    _uuid(reply["notice_id"])
                    with self._write() as db:
                        db.execute(
                            """INSERT INTO order_probe_recovery(approval_id,stop_ack) VALUES(?,1)
                                   ON CONFLICT(approval_id) DO UPDATE SET stop_ack=1""",
                            (e.approval_id,),
                        )
            return "review_required"
        if receipt is None and row["evidence"] is None:
            control.stopped(row["stopped"])
            return "awaiting_signature"
        approval = json.loads(row["approval"])
        envelope = _canonical(receipt) if receipt is not None else row["evidence"]
        signed = json.loads(envelope)
        signed_at = verify_probe_pair(
            approval,
            signed,
            control=self.authority.control,
            runner=self.authority.registered.key,
            expected=e,
            now=self._now(),
            expected_instrument=f"{self.authority.symbol}-PERP.BINANCE",
        )
        evidence = _verified(signed, self.authority.registered.key, receipt=True)
        attempt = json.loads(row["attempt"])
        order = evidence["order"]
        start = json.loads(row["started"])
        confirmed = json.loads(row["confirmation"])
        _require(
            evidence["started_at"] == start["started_at"]
            and order["venue_order_id"] == row["resting_id"]
            and order["price"] == attempt["price"]
            and order["quantity"] == attempt["quantity"]
            and _time(attempt["reserved_at"])
            <= _time(order["submitted_at"])
            <= _time(confirmed["local_deadline_at"])
            and _time(order["terminal_observed_at"]) <= _time(stopped["stopped_at"]) <= signed_at
        )
        with self._write() as db:
            latest = self._record(db)
            _require(latest["evidence"] in (None, envelope))
            db.execute(
                "UPDATE order_probe_execution SET evidence=? WHERE approval_id=?",
                (envelope, e.approval_id),
            )
        if row["closed"] is None:
            response = stop_reply if stop_reply is not None else control.stopped(row["stopped"])
            _uuid(response["notice_id"])
            _require(
                type(response["schema_version"]) is int
                and response["schema_version"] == 1
                and response["approval_id"] == e.approval_id
                and response["execution_id"] == e.execution_id
                # A lost reply or a delayed receipt may require submitting
                # the same stored stop again. The signed evidence and the
                # exact confirmed execution in the closed case remain mandatory.
                and response["effect"] in ("matched_confirmed_execution", "replayed")
                and response["alerted"] is False
                and _time(stopped["stopped_at"]) <= _time(response["received_at"]) <= self._now()
            )
            result = control.close(_canonical({"signed_receipt": signed}))
            case = result["case"]
            auth = _confirmed_approval(approval, self.authority.control, e)
            _require(
                result["disposition"] == "closed_passed"
                and result["receipt_id"] == case["receipt"]["receipt_id"] == evidence["receipt_id"]
                and case["receipt"]["result"] == "passed"
                and signed_at <= _time(case["receipt"]["received_at"]) <= self._now()
                and case["status"] == "closed"
                and case["conclusion"] == "passed"
                and case["result_unknown"] is False
                and case["approval"]["approval_digest"] == e.approval_digest
                and case["approval"]["approved_at"] == auth["approved_at"]
                and case["approval"]["expires_at"] == auth["expires_at"]
                and case["approval"]["approval_id"] == e.approval_id
                and case["payload_digest"] == auth["frozen_request_digest"]
                and case["execution"]["execution_id"] == e.execution_id
                and case["execution"]["start_confirmed_at"] == confirmed["confirmed_at"]
                and case["execution"]["stopped_result"] == "passed"
                and case["execution"]["stopped_at"] == response["received_at"]
                and case["approval"]["client_order_id"] == auth["client_order_id"]
                and case["requested_acting_role"] in {"operator", "strategist"}
                and case["decision"]["decided_acting_role"] in {"admin", "finance"}
                and auth["approved_at"] == case["decision"]["decided_at"]
                and _time(auth["approved_at"])
                <= _time(case["execution_confirmation"]["confirmed_at"])
                <= _time(case["approval"]["delivered_at"])
                <= _time(start["started_at"])
                and case["execution_confirmation"]["confirmed_by"] == auth["requested_by"]
                and case["decision"]["decision"] == "approve"
                and case["decision"]["decided_by"] == auth["approved_by"]
                and all(
                    _canonical(case[k]) == _canonical(auth[k])
                    for k in (
                        "request_id",
                        "tenant_id",
                        "runner_id",
                        "credential_scope_id",
                        "credential_scope_digest",
                        "venue_account_key",
                        "trading_mode",
                        "instrument_id",
                        "side",
                        "requested_by",
                        "requested_at",
                        "order_type",
                        "time_in_force",
                        "max_notional",
                        "price_bounds",
                        "notional_currency",
                        "maximum_loss",
                        "unexpected_fill_disposition",
                    )
                )
            )
            with self._write() as db:
                db.execute(
                    "UPDATE order_probe_execution SET closed=? WHERE approval_id=? AND closed IS NULL",
                    (_canonical(result), e.approval_id),
                )
        self.authority.record_completed_probe(CompletedProbe(e, approval, signed), now=self._now())
        return "handed_off"
