"""Respond to CONTROL investigations using only signed, read-only account observations."""

from __future__ import annotations

import base64
import json
import os
import re
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from custos.core.account_verification import AccountVerifier, _db
from custos.core.order_probe_evidence import _canonical, _time, _uuid
from custos.core.order_probe_execution import ProbeRefused
from custos.core.utc_time import render_utc
from custos.core.venue_proxy import venue_proxy_from_environment
from custos.engines.nautilus.binance_account_reader import BinanceAccountReader, VenueOrder
from custos.engines.nautilus.binance_key_restrictions import (
    BinanceKeyRestrictionsReader,
    judge_key_restrictions,
)
from custos.engines.nautilus.binance_order_probe import _amount, _ms
from custos.engines.nautilus.binance_rest import BinanceRestClient, RestLimits

INQUIRY = "/api/v1/runner-order-probes/investigations"
ANSWERS = "/api/v1/runner-order-probes/expiry-check-answers"
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _require(ok: bool) -> None:
    if not ok:
        raise ProbeRefused("invalid order probe investigation")


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _sign(v: AccountVerifier, payload: dict[str, Any]) -> bytes:
    key = v.client.credential
    subject = (
        f"custos.order-probe.expiry-check.v1.{key.tenant_id}.{key.runner_id}.live."
        f"{payload['approval_id']}.{payload['answer_id']}"
    ).encode()
    data = _canonical(payload)
    _require(len(data) <= 655360)
    frame = (
        b"CUSTOS-ORDER-PROBE-EXPIRY-CHECK-V1\0"
        + len(subject).to_bytes(4, "big")
        + subject
        + len(data).to_bytes(8, "big")
        + data
    )
    return _canonical(
        {
            "schema_version": 1,
            "signed_answer": {
                "schema_version": 1,
                "event_encoding": "application/json;base64url",
                "event_bytes": _encode(data),
                "signature_key_id": key.machine_key_id,
                "signature_profile": "custos-order-probe-expiry-check-v1-exact-bytes",
                "signature": _encode(base64.b64decode(key.sign(frame), validate=True)),
            },
        }
    )


def _summary(row: VenueOrder) -> dict[str, Any]:
    _require(row.price > 0 and row.quantity > 0 and row.order_id > 0)
    status = "expired" if row.status == "EXPIRED_IN_MATCH" else row.status.lower()
    _require(status in ("new", "partially_filled", "filled", "canceled", "expired", "rejected"))
    return {
        "venue_order_id": str(row.order_id),
        "client_order_id": row.client_order_id
        if re.fullmatch(r"[A-Za-z0-9._-]{1,36}", row.client_order_id)
        else None,
        "side": row.side,
        "price": _amount(row.price),
        "quantity": _amount(row.quantity),
        "status": status,
        "created_at": render_utc(EPOCH + timedelta(milliseconds=row.created_ms)),
    }


def _reading(
    credential: dict[str, Any], job: dict[str, Any], symbol: str, clock: Callable[[], datetime]
) -> dict[str, Any]:
    proxy = venue_proxy_from_environment(os.environ)
    _require(
        judge_key_restrictions(
            BinanceKeyRestrictionsReader(credential, proxy=proxy).read()
        ).accepted
    )
    reader = BinanceAccountReader(
        BinanceRestClient(
            trading_mode="live",
            credential=credential,
            proxy=proxy,
            limits=RestLimits(connect_secs=3, read_secs=5, total_secs=5, receive_window_ms=5000),
        ).reads(),
        whole_secs=15,
    )
    _require(job["venue_account_key"]["value"] == f"binance:{reader.account_uid().value}")
    queried = clock()
    start = _ms(_time(job["approval_approved_at"])) - 30000
    sample = reader.clock().value
    _require(abs(sample.server_ms - _ms(queried)) + sample.uncertain_ms <= 30000)
    _require(start < sample.server_ms and sample.server_ms - start <= 3 * 86400000)
    before = reader.account([symbol]).value
    working = reader.working_orders(symbol).value
    orders = reader.orders_between(symbol, start, sample.server_ms).value
    conditional = reader.conditional_orders_between(symbol, start, sample.server_ms).value
    fills = reader.fills_between(symbol, start, sample.server_ms).value
    after = reader.account([symbol]).value
    _require(before == after and not after.dual_side_position and not after.multi_assets_margin)
    _require(not conditional and not working.conditional)
    _require(len(orders) <= 1000 and len(working.ordinary) <= 1000)
    # Never infer a clean history from a truncated order list, an unidentified
    # fill or a position whose positive and negative sides merely net to zero.
    _require(not fills or bool(orders))
    _require(bool(working.ordinary) or not after.open_orders)
    _require(not after.positions or after.net(symbol) != 0)
    venue = EPOCH + timedelta(milliseconds=sample.server_ms)
    return {
        "queried_at": render_utc(queried),
        "venue_server_time": render_utc(venue),
        "open_orders": [_summary(x) for x in working.ordinary],
        "orders_since_approval": [_summary(x) for x in orders],
        "position_quantity": _amount(after.net(symbol)),
        "outcome": "activity_found" if working.ordinary or orders or after.positions else "clear",
    }


def investigate(v: AccountVerifier, clock: Callable[[], datetime]) -> bool:
    """Retry the identical answer after a lost reply. Never call a venue write method."""
    key = v.client.credential
    key.assert_active(now=clock())
    _require(
        key.machine_key_id == v.registered.key.key_id
        and key.public_key_bytes == v.registered.key.public_key
    )
    v.client.verify_active(require_live=True)
    _require(not v.database.is_symlink() and v.database.parent.stat().st_mode & 0o077 == 0)
    with closing(_db(v.database)) as db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("""CREATE TABLE IF NOT EXISTS probe_answer_outbox(
           singleton INTEGER PRIMARY KEY CHECK(singleton=1),answer TEXT NOT NULL,
           approval TEXT NOT NULL,runner TEXT NOT NULL,scope TEXT NOT NULL,key_id TEXT NOT NULL,
           body BLOB NOT NULL)""")
        pending = db.execute(
            "SELECT answer,approval,runner,scope,key_id,body FROM probe_answer_outbox"
        ).fetchone()
        if pending is None:
            result = v.client.post(
                INQUIRY,
                {
                    "schema_version": 1,
                    "credential_scope_id": str(v.scope_id),
                },
                correlation_id=uuid4(),
            )
            _require(
                set(result) == {"schema_version", "investigation"}
                and type(result["schema_version"]) is int
                and result["schema_version"] == 1
            )
            job = result["investigation"]
            if job is None:
                return False
            _require(
                isinstance(job, dict)
                and set(job)
                == {
                    "tenant_id",
                    "runner_id",
                    "trading_mode",
                    "credential_scope_id",
                    "credential_scope_digest",
                    "approval_id",
                    "approval_digest",
                    "request_id",
                    "instrument_id",
                    "venue_account_key",
                    "approval_approved_at",
                    "approval_expires_at",
                    "check_not_before",
                    "approval_received",
                }
            )
            _require(
                job["tenant_id"] == key.tenant_id
                and job["runner_id"] == str(key.runner_id)
                and job["trading_mode"] == "live"
                and job["credential_scope_id"] == str(v.scope_id)
                and job["instrument_id"] == f"{v.symbol}-PERP.BINANCE"
                and job["venue_account_key"]["kind"] == "venue_binance_uid"
                and re.fullmatch("binance:[1-9][0-9]{0,15}", job["venue_account_key"]["value"])
                is not None
                and re.fullmatch("[a-f0-9]{64}", job["approval_digest"]) is not None
            )
            _uuid(job["request_id"])
            approval = _uuid(job["approval_id"])
            expiry = _time(job["approval_expires_at"])
            earliest = _time(job["check_not_before"])
            _require(
                _time(job["approval_approved_at"]) + timedelta(hours=2) == expiry
                and expiry + timedelta(seconds=120) == earliest
                and earliest < clock()
            )
            credential = v.vault.decrypt(str(v.scope_id))
            digest = credential.get("scope_digest")
            _require(
                credential.get("permission_scope") == "trade_no_withdraw"
                and isinstance(digest, str)
                and re.fullmatch("[a-f0-9]{64}", digest) is not None
            )
            _require(job["credential_scope_digest"] == digest)
            received = False
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='order_probe_execution'"
            ).fetchone():
                received = (
                    db.execute(
                        "SELECT 1 FROM order_probe_execution WHERE approval_id=?", (approval,)
                    ).fetchone()
                    is not None
                )
            try:
                observation = _reading(credential, job, v.symbol, clock)
            except Exception:
                # No venue error or private parameter belongs on the wire.
                observation = {
                    "queried_at": render_utc(clock()),
                    "venue_server_time": None,
                    "open_orders": [],
                    "orders_since_approval": [],
                    "position_quantity": None,
                    "outcome": "query_failed",
                }
            answer = str(uuid4())
            payload = {k: value for k, value in job.items() if k != "credential_scope_digest"}
            payload.update(
                observation,
                schema_version=1,
                contract="alephain.custos.order-probe-expiry-check.v1",
                answer_id=answer,
                approval_received=received,
                initiation="approval_holder" if received else "control_recheck",
                signed_at=render_utc(clock()),
            )
            body = _sign(v, payload)
            pending = (
                answer,
                approval,
                str(key.runner_id),
                str(v.scope_id),
                key.machine_key_id,
                body,
            )
            db.execute("INSERT INTO probe_answer_outbox VALUES(1,?,?,?,?,?,?)", pending)
            db.commit()
        answer, approval, runner, scope, key_id, body = pending
        _require(
            (runner, scope, key_id) == (str(key.runner_id), str(v.scope_id), key.machine_key_id)
        )
        ack = v.client.post(ANSWERS, json.loads(body), correlation_id=uuid4())
        _require(
            ack.get("answer_id") == answer
            and ack.get("approval_id") == approval
            and ack.get("schema_version") == 1
            and ack.get("effect")
            in (
                "closed_expired_unexecuted",
                "moved_to_review",
                "evidence_only_confirmed_case",
                "evidence_only_case_closed",
                "reopened_from_expired_unexecuted",
                "rejected_queried_before_due",
                "replayed",
            )
        )
        db.execute("""CREATE TABLE IF NOT EXISTS probe_answer_history(
            answer TEXT PRIMARY KEY, approval TEXT NOT NULL,body BLOB NOT NULL)""")
        db.execute(
            "INSERT INTO probe_answer_history VALUES (?,?,?) ON CONFLICT(answer) DO NOTHING",
            (answer, approval, body),
        )
        _require(
            db.execute(
                "SELECT body FROM probe_answer_history WHERE answer=?", (answer,)
            ).fetchone()[0]
            == body
        )
        db.execute("DELETE FROM probe_answer_outbox WHERE answer=? AND body=?", (answer, body))
        db.commit()
        return True
