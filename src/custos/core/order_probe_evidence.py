"""Offline checks for the draft CONTROL probe contract. No execution or signing authority.

Callers supply the pinned public keys and the expected, separately confirmed
request. Never accept either from the incoming envelope. This module cannot
issue an order, register a key, or promote a deployment.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from typing import Any
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

_LIMITS = {
    "absolute_max_notional": "20",
    "venue_min_notional_multiple": "2",
    "max_price_offset_fraction": "0.05",
    "min_price_offset_fraction": "0.01",
    "max_resting_seconds": 60,
    "cancel_retry_budget_seconds": 30,
    "local_start_margin_seconds": 30,
    "max_venue_clock_skew_seconds": 30,
    "loss_escalation_threshold": "1",
}
_BOUND = (
    "tenant_id",
    "runner_id",
    "trading_mode",
    "credential_scope_id",
    "credential_scope_digest",
    "venue_account_key",
    "request_id",
    "approval_id",
    "client_order_id",
    "instrument_id",
    "side",
)
_APPROVAL = set(_BOUND) | {
    "schema_version",
    "contract",
    "order_type",
    "time_in_force",
    "max_notional",
    "notional_currency",
    "price_bounds",
    "limits",
    "maximum_loss",
    "unexpected_fill_disposition",
    "frozen_request_digest",
    "requested_by",
    "requested_at",
    "approved_by",
    "approved_at",
    "expires_at",
}
_RECEIPT = set(_BOUND) | {
    "schema_version",
    "contract",
    "approval_digest",
    "execution_id",
    "exposure_at_signing",
    "filled_quantity",
    "fills",
    "final_query_at",
    "local_reject_reason",
    "order",
    "receipt_id",
    "result",
    "signed_at",
    "started_at",
    "venue_time_check",
}


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("probe evidence does not match the confirmed request")


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()


def _decode(value: str) -> bytes:
    _require(isinstance(value, str) and 0 < len(value) <= 65536)
    raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    _require(base64.urlsafe_b64encode(raw).rstrip(b"=").decode() == value)
    return raw


def _uuid(value: str) -> str:
    _require(isinstance(value, str) and str(UUID(value)) == value and UUID(value).int > 0)
    return value


def _time(value: str) -> datetime:
    _require(
        isinstance(value, str)
        and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{3}(?:\d{3})?)?Z", value, re.ASCII)
        is not None
    )
    _require("." not in value or not value.endswith("000Z"))
    return datetime.fromisoformat(value)


def _positive(value: str) -> Decimal:
    _require(
        isinstance(value, str)
        and len(value) <= 30
        and re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?", value) is not None
    )
    _require(len(value.partition(".")[2]) <= 28 and 0 < int(value.replace(".", "")) < 2**96)
    return Decimal(value)


@dataclass(frozen=True)
class ProbeKey:
    key_id: str
    public_key: bytes


@dataclass(frozen=True)
class ConfirmedProbe:
    """Expected from the independent local account and the CONTROL confirmation."""

    tenant_id: str
    runner_id: str
    credential_scope_id: str
    credential_scope_digest: str
    binance_uid: str
    approval_id: str
    execution_id: str
    approval_digest: str


def _verified(envelope: dict[str, Any], key: ProbeKey, *, receipt: bool) -> dict[str, Any]:
    purpose = "custos-order-probe-receipt-v1" if receipt else "crucible-order-probe-approval-v1"
    _require(
        isinstance(envelope, dict)
        and set(envelope)
        == {
            "event_bytes",
            "event_encoding",
            "schema_version",
            "signature",
            "signature_key_id",
            "signature_profile",
        }
    )
    _require(
        type(envelope["schema_version"]) is int
        and envelope["schema_version"] == 1
        and envelope["event_encoding"] == "application/json;base64url"
        and envelope["signature_profile"] == purpose + "-exact-bytes"
        and bool(key.key_id)
        and envelope["signature_key_id"] == key.key_id
    )
    raw = _decode(envelope["event_bytes"])
    value = json.loads(raw.decode())
    _require(isinstance(value, dict) and set(value) == (_RECEIPT if receipt else _APPROVAL))
    tenant = value["tenant_id"]
    _require(isinstance(tenant, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", tenant) is not None)
    prefix = "custos.order-probe.receipt.v1" if receipt else "crucible.order-probe.approval.v1"
    parts = [prefix, tenant, _uuid(value["runner_id"]), "live", _uuid(value["approval_id"])]
    if receipt:
        parts.append(_uuid(value["execution_id"]))
    subject = ".".join(parts).encode()
    frame = (
        purpose.upper().encode()
        + b"\0"
        + len(subject).to_bytes(4, "big")
        + subject
        + len(raw).to_bytes(8, "big")
        + raw
    )
    try:
        Ed25519PublicKey.from_public_bytes(key.public_key).verify(
            _decode(envelope["signature"]), frame
        )
    except InvalidSignature:
        raise ValueError("probe evidence signature invalid") from None
    _require(
        _canonical(value) == raw
        and value["trading_mode"] == "live"
        and value["contract"]
        == (
            "alephain.custos.order-probe-receipt.v1"
            if receipt
            else "alephain.crucible.order-probe-approval.v1"
        )
        and type(value["schema_version"]) is int
        and value["schema_version"] == 1
    )
    return value


def _confirmed_approval(
    approval: dict[str, Any], control: ProbeKey, expected: ConfirmedProbe
) -> dict[str, Any]:
    a = _verified(approval, control, receipt=False)
    _require(hashlib.sha256(_canonical(a)).hexdigest() == expected.approval_digest)
    _require(
        a["tenant_id"] == expected.tenant_id
        and a["runner_id"] == expected.runner_id
        and a["approval_id"] == expected.approval_id
        and _uuid(a["credential_scope_id"]) == expected.credential_scope_id
        and a["credential_scope_digest"] == expected.credential_scope_digest
    )
    for field in ("credential_scope_digest", "frozen_request_digest"):
        _require(isinstance(a[field], str) and re.fullmatch("[0-9a-f]{64}", a[field]) is not None)
    _uuid(a["request_id"])
    _uuid(expected.execution_id)
    _require(_uuid(a["requested_by"]) != _uuid(a["approved_by"]))
    _require(
        re.fullmatch("[1-9][0-9]{0,15}", expected.binance_uid) is not None
        and int(expected.binance_uid) < 2**53
        and a["venue_account_key"]
        == {"kind": "venue_binance_uid", "value": "binance:" + expected.binance_uid}
    )
    _require(
        a["client_order_id"] == "op1-" + UUID(expected.approval_id).hex
        and a["side"] in ("buy", "sell")
        and a["order_type"] == "limit"
        and a["time_in_force"] == "GTX"
        and a["notional_currency"] == "USDT"
        and _canonical(a["limits"]) == _canonical(_LIMITS)
        and a["unexpected_fill_disposition"] == "stop_without_auto_flatten_manual_review"
        and _canonical(a["maximum_loss"])
        == _canonical(
            {
                "basis": "notional_plus_price_move_until_manual_flatten",
                "bounded": False,
                "escalation_threshold": "1",
            }
        )
    )
    return a


def verify_probe_pair(
    approval: dict[str, Any],
    receipt: dict[str, Any],
    *,
    control: ProbeKey,
    runner: ProbeKey,
    expected: ConfirmedProbe,
    now: datetime,
    expected_instrument: str | None = None,
) -> datetime:
    """Check a completed live probe pair offline. Never use this as permission to send."""
    _require(
        control.public_key != runner.public_key
        and runner.key_id == "ed25519-" + hashlib.sha256(runner.public_key).hexdigest()[:32]
    )
    a = _confirmed_approval(approval, control, expected)
    r = _verified(receipt, runner, receipt=True)
    _require(all(a[name] == r[name] for name in _BOUND))
    if expected_instrument is not None:
        _require(a["instrument_id"] == expected_instrument)
    _require(
        r["execution_id"] == expected.execution_id
        and r["approval_digest"] == expected.approval_digest
    )
    _uuid(r["receipt_id"])
    order = r["order"]
    _require(
        r["result"] == "passed"
        and r["filled_quantity"] == "0"
        and r["fills"] == []
        and r["exposure_at_signing"] is None
        and r["local_reject_reason"] is None
        and isinstance(order, dict)
        and set(order)
        == {
            "notional",
            "price",
            "quantity",
            "submitted_at",
            "terminal_observed_at",
            "terminal_status",
            "venue_order_id",
        }
        and order["terminal_status"] == "canceled"
        and isinstance(order["venue_order_id"], str)
        and bool(order["venue_order_id"])
    )
    bounds = a["price_bounds"]
    _require(isinstance(bounds, dict) and set(bounds) == {"min_price", "max_price"})
    price = _positive(order["price"])
    _require(_positive(bounds["min_price"]) <= price <= _positive(bounds["max_price"]))
    with localcontext() as ctx:
        ctx.prec = 60
        _require(
            price * _positive(order["quantity"])
            == _positive(order["notional"])
            <= _positive(a["max_notional"])
            <= 20
        )
    clock = r["venue_time_check"]
    _require(
        isinstance(clock, dict)
        and set(clock) == {"checked_at", "venue_server_time", "abs_skew_millis"}
    )
    checked = _time(clock["checked_at"])
    skew = clock["abs_skew_millis"]
    _require(
        type(skew) is int
        and 0 <= skew <= 30000
        and abs(_time(clock["venue_server_time"]) - checked) == timedelta(milliseconds=skew)
    )
    start, expiry = _time(r["started_at"]), _time(a["expires_at"])
    _require(
        now.tzinfo is not None
        and _time(a["requested_at"])
        <= _time(a["approved_at"])
        <= checked
        <= start
        <= _time(order["submitted_at"])
        <= _time(order["terminal_observed_at"])
        <= _time(r["final_query_at"])
        <= _time(r["signed_at"])
        <= now.astimezone(UTC)
        and start + timedelta(seconds=30) <= expiry
        and _time(order["submitted_at"]) < expiry
    )
    return _time(r["signed_at"])
