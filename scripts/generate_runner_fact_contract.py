#!/usr/bin/env python3
"""Generate the canonical first-production RunnerFact V1 authority assets."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sys
from pathlib import Path
from typing import Any
from uuid import UUID

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from custos.core.opening_inventory_contract import OpeningInventory, unavailable_opening_inventory
from custos.core.runner_fact import (
    FILL_CORRECTION_KIND,
    OPENING_RELEASE_FACT_KIND,
    ORDER_ATTRIBUTION_SOURCES,
    ORDER_CONTINGENCY_TYPES,
    ORDER_EVENT_FIELDS,
    ORDER_EVENT_KIND,
    ORDER_EVENTS,
    ORDER_EXECUTION_RELATIONS,
    ORDER_PRICE_RULES,
    ORDER_PURPOSES,
    ORDER_STATUS_AFTER_VOID,
    ORDER_TIME_IN_FORCE,
    ORDER_TYPES,
    ORDER_UNATTRIBUTED_REASONS,
    RUNNER_FACT_KIND_PROJECTORS,
    RUNNER_FACT_SCHEMA_VERSION,
    RUNNER_FACT_SIGNING_DOMAIN,
    RUNNER_FACT_SIGNING_HEADER_FIELDS,
    TERMINAL_VALUATION_KIND,
    TERMINAL_VALUATION_REASON_CODES,
    RunnerFactAuthority,
    RunnerFactIdentity,
    capability_binding_evidence_digest,
    capability_scope_binding_values,
    command_lifecycle_event_id,
    equity_snapshot,
    execution_fill,
    fill_correction_fact,
    heartbeat,
    normalize_capability_scope_bindings,
    order_event_fact,
    position_closed,
    position_snapshot,
    reconciliation_period_closed,
    runner_fact_capability_shape,
    runner_fact_event_id,
    runner_fact_signing_header,
    runner_fact_signing_preimage,
    settlement_fee,
    settlement_fill,
    settlement_period_closed,
    terminal_valuation,
    valuation_checkpoint,
    venue_ledger_snapshot_facts,
)

ROOT = Path(__file__).resolve().parents[1]
AUTHORITY_COORDINATE = "custos.runner-fact.v1"
# Raised only when the wire shape or the meaning of a field changes; a change to
# descriptive text alone keeps the revision.
CONTRACT_ID = "alephain.custos.runner_fact_batch.v1"
CONTRACT_REVISION = 10
TENANT_ID = "acme"
MODE = "sandbox"
RUNNER_ID = UUID("10000000-0000-4000-8000-000000000001")
INSTANCE_ID = UUID("20000000-0000-4000-8000-000000000002")
SPEC_ID = UUID("30000000-0000-4000-8000-000000000003")
STRATEGY_ID = UUID("40000000-0000-4000-8000-000000000004")
CAPABILITY_ID = UUID("50000000-0000-4000-8000-000000000005")
SPEC_DIGEST = "a" * 64
POLICY_DIGEST = "c" * 64
COMMAND_FINGERPRINT = "e" * 64
BATCH_ID = UUID("60000000-0000-4000-8000-000000000006")
EMITTED_AT = "2026-07-15T08:00:00Z"
PRIVATE_KEY_BYTES = bytes(range(1, 33))
# The stop-boundary vector continues the golden stream: one more batch in the
# running generation, then the stop generation's lifecycle and terminal facts.
STOP_COMMAND_FINGERPRINT = "d" * 64
TERMINAL_RUN_BATCH_ID = UUID("60000000-0000-4000-8000-000000000007")
TERMINAL_STOP_BATCH_ID = UUID("60000000-0000-4000-8000-000000000008")
CREDENTIAL_SCOPE_ID = "91000000-0000-4000-8000-000000000011"
CREDENTIAL_SCOPE_DIGEST = "a" * 64
# The lineage vector is its own stream: a capability on the current shape that
# also declares order lineage and fill correction, on another instance.
LINEAGE_INSTANCE_ID = UUID("20000000-0000-4000-8000-000000000015")
LINEAGE_CAPABILITY_ID = UUID("50000000-0000-4000-8000-000000000015")
LINEAGE_BATCH_ID = UUID("60000000-0000-4000-8000-000000000015")
# A synthetic image runtime: a well-formed declaration, not a published image.
# A runner writes its own observed runtime when it publishes; nothing copies this.
RUNTIME = {
    "distribution": "oci_image",
    "image_digest": "sha256:" + "7" * 64,
    "source_revision": "8" * 40,
    "engine": "nautilus",
    "engine_version": "2.0.0rc5+sodex.2",
}

SCHEMA_PATH = Path("docs/gateway-contract/v1/runner_fact_batch_v1.schema.json")
GOLDEN_PATH = Path("docs/authority/runner-fact-golden-v1.json")
CAPABILITY_MANIFEST_PATH = Path("docs/authority/runner-fact-capability-manifest-v1.json")
CAPABILITY_RECEIPT_PATH = Path("docs/authority/runner-fact-capability-receipt-golden-v1.json")
PARITY_PATH = Path("docs/authority/runner-fact-parity-matrix-v1.json")
SIGNING_PREIMAGE_PATH = Path("docs/authority/runner-fact-signing-preimage-golden-v1.json")
TERMINAL_BOUNDARY_PATH = Path("docs/authority/runner-fact-terminal-boundary-golden-v1.json")
LINEAGE_PATH = Path("docs/authority/runner-fact-lineage-golden-v1.json")
OPENING_RELEASE_PATH = Path("docs/authority/runner-fact-opening-release-golden-v1.json")
INDEX_PATH = Path("docs/authority/runner-fact-contract-assets-v1.json")
RECEIPT_PATH = Path("docs/authority/receipts/custos-runner-fact-v1-producer-receipt.json")


def _canonical(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _pretty(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sidecar(path: Path, value: bytes) -> bytes:
    return f"{_sha256(value)}  {path.name}\n".encode("ascii")


def _object_schema(
    kind: str,
    fields: dict[str, Any],
    *,
    optional: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    properties = {
        "kind": {"const": kind},
        "event_id": {"$ref": "#/$defs/uuid"},
        "seq": {"type": "integer", "minimum": 1},
        **fields,
    }
    return {
        "type": "object",
        "additionalProperties": False,
        "required": [name for name in properties if name not in optional],
        "properties": properties,
    }


# The consumer holds a decimal in a 96-bit mantissa with at most 28 fractional
# digits. A pattern can state the scale and a 29-digit ceiling; the exact
# ceiling, 2**96 - 1, is enforced where the runner renders the value.
_DECIMAL_SCALE_AND_DIGITS = r"(?![^.]*\.[0-9]{29})(?=-?(?:0\.0*)?(?:[0-9]\.?){1,29}$)"


def _identifier(max_length: int) -> dict[str, Any]:
    """An identifier the consumer bounds in UTF-8 bytes and keeps free of
    control characters. JSON Schema counts characters, so maxLength is a first
    check; the byte bound is exact where the runner builds the fact."""

    return {
        "type": "string",
        "minLength": 1,
        "maxLength": max_length,
        "pattern": r"^[^\u0000-\u001f\u007f-\u009f]+$",
    }


def _schema() -> dict[str, Any]:
    # Zero has no sign: the runner writes "0", and a consumer reading a decimal
    # type cannot keep the sign of "-0".
    decimal = {
        "type": "string",
        "pattern": "^"
        + _DECIMAL_SCALE_AND_DIGITS
        + r"(?:0|-?(?:[1-9][0-9]*(?:\.[0-9]*[1-9])?|0\.[0-9]*[1-9]))$",
    }
    unsigned_decimal = {
        "type": "string",
        "pattern": "^" + _DECIMAL_SCALE_AND_DIGITS + r"(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?$",
    }
    currency = {"enum": ["USD", "USDT", "USDC", "BTC", "ETH", "VUSDC", "VBTC", "VETH"]}
    timestamp = {
        "type": "string",
        "pattern": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{3,9})?Z$",
    }
    non_empty = {"type": "string", "minLength": 1}
    settlement_period = {
        "type": "string",
        "pattern": r"^[0-9]{4}-(?:0[1-9]|1[0-2])$",
    }
    uuid = {
        "type": "string",
        "pattern": r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    }
    digest = {"type": "string", "pattern": r"^[0-9a-f]{64}$"}
    side = {"enum": ["buy", "sell"]}
    wallet_type = {"type": "string", "pattern": r"^[a-z][a-z0-9_]{0,63}$"}
    sub_account = {
        "oneOf": [
            {
                "type": "string",
                "pattern": r"^[^\s\x00-\x1f\x7f](?:[^\x00-\x1f\x7f]{0,126}[^\s\x00-\x1f\x7f])?$",
            },
            {"type": "null"},
        ]
    }
    optional_non_empty = {"oneOf": [non_empty, {"type": "null"}]}
    positive_decimal = {
        "type": "string",
        "pattern": "^"
        + _DECIMAL_SCALE_AND_DIGITS
        + r"(?:[1-9][0-9]*(?:\.[0-9]*[1-9])?|0\.[0-9]*[1-9])$",
    }
    balance = {
        "type": "object",
        "additionalProperties": False,
        "required": ["wallet_type", "sub_account", "asset", "currency", "total", "available"],
        "properties": {
            "wallet_type": wallet_type,
            "sub_account": sub_account,
            "asset": _identifier(64),
            "currency": currency,
            "total": unsigned_decimal,
            "available": unsigned_decimal,
        },
    }
    ledger_position = {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "venue_position_id",
            "instrument",
            "side",
            "quantity",
            "avg_entry_price",
            "currency",
        ],
        "properties": {
            "venue_position_id": _identifier(256),
            "instrument": _identifier(128),
            "side": side,
            "quantity": unsigned_decimal,
            "avg_entry_price": {"oneOf": [unsigned_decimal, {"type": "null"}]},
            "currency": currency,
        },
    }
    ledger_fill = {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "venue_trade_id",
            "venue_order_id",
            "instrument",
            "side",
            "quantity",
            "price",
            "fee",
            "currency",
            "occurred_at",
        ],
        "properties": {
            "venue_trade_id": _identifier(256),
            "venue_order_id": _identifier(256),
            "instrument": _identifier(128),
            "side": side,
            "quantity": unsigned_decimal,
            "price": unsigned_decimal,
            "fee": unsigned_decimal,
            "currency": currency,
            "occurred_at": timestamp,
        },
    }
    ledger_fee = {
        "type": "object",
        "additionalProperties": False,
        "required": ["fee_id", "kind", "currency", "amount", "occurred_at"],
        "properties": {
            "fee_id": _identifier(256),
            "kind": _identifier(128),
            "currency": currency,
            "amount": unsigned_decimal,
            "occurred_at": timestamp,
        },
    }
    completeness_fields = (
        "balances_complete",
        "positions_complete",
        "fills_complete",
        "fees_complete",
        "cash_flows_complete",
    )
    completeness = {
        "type": "object",
        "additionalProperties": False,
        "required": list(completeness_fields),
        "properties": {name: {"type": "boolean"} for name in completeness_fields},
    }
    cash_flow_endpoint = {
        "type": "object",
        "additionalProperties": False,
        "required": ["wallet_type", "sub_account"],
        "properties": {"wallet_type": wallet_type, "sub_account": sub_account},
    }
    endpoint_or_null = {"oneOf": [cash_flow_endpoint, {"type": "null"}]}
    destination = {
        "type": "object",
        "additionalProperties": False,
        "required": ["address", "network", "memo"],
        "properties": {
            "address": non_empty,
            "network": optional_non_empty,
            "memo": optional_non_empty,
        },
    }

    def cash_flow_rule(
        kinds: list[str], *, source: bool, target: bool, uid: bool, withdrawal: bool
    ) -> dict[str, Any]:
        present = cash_flow_endpoint
        absent = {"type": "null"}
        return {
            "if": {"properties": {"kind": {"enum": kinds}}},
            "then": {
                "properties": {
                    "from": present if source else absent,
                    "to": present if target else absent,
                    "counterparty_uid": non_empty if uid else absent,
                    **({} if withdrawal else {"destination": absent}),
                }
            },
        }

    ledger_cash_flow = {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "cash_flow_id",
            "kind",
            "from",
            "to",
            "counterparty_uid",
            "currency",
            "amount",
            "fee",
            "fee_currency",
            "occurred_at",
            "external_reference",
            "destination",
        ],
        "properties": {
            "cash_flow_id": _identifier(256),
            "kind": {
                "enum": [
                    "internal_transfer",
                    "sub_account_transfer",
                    "uid_transfer_out",
                    "uid_transfer_in",
                    "deposit",
                    "withdrawal",
                ]
            },
            "from": endpoint_or_null,
            "to": endpoint_or_null,
            "counterparty_uid": optional_non_empty,
            "currency": currency,
            "amount": positive_decimal,
            "fee": unsigned_decimal,
            "fee_currency": currency,
            "occurred_at": timestamp,
            "external_reference": optional_non_empty,
            "destination": {"oneOf": [destination, {"type": "null"}]},
        },
        "allOf": [
            cash_flow_rule(
                ["internal_transfer", "sub_account_transfer"],
                source=True,
                target=True,
                uid=False,
                withdrawal=False,
            ),
            cash_flow_rule(
                ["uid_transfer_out"], source=True, target=False, uid=True, withdrawal=False
            ),
            cash_flow_rule(
                ["uid_transfer_in"], source=False, target=True, uid=True, withdrawal=False
            ),
            cash_flow_rule(["deposit"], source=False, target=True, uid=False, withdrawal=False),
            cash_flow_rule(["withdrawal"], source=True, target=False, uid=False, withdrawal=True),
        ],
    }
    position_row = {
        "type": "object",
        "additionalProperties": False,
        "required": ["instrument", "quantity", "mark_price", "currency"],
        "properties": {
            "instrument": _identifier(128),
            "quantity": decimal,
            "mark_price": unsigned_decimal,
            "currency": currency,
        },
    }
    venue_ref = {
        "type": "object",
        "additionalProperties": False,
        "required": ["venue", "snapshot_id"],
        "properties": {"venue": _identifier(128), "snapshot_id": uuid},
    }
    opening_uuid = {
        "type": "string",
        "pattern": r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
        "not": {"const": "00000000-0000-0000-0000-000000000000"},
    }
    facts = {
        "execution_fill": _object_schema(
            "execution_fill",
            {
                "venue": _identifier(128),
                "venue_trade_id": _identifier(256),
                "client_order_id": {"oneOf": [_identifier(256), {"type": "null"}]},
                "venue_order_id": _identifier(256),
                "instrument": _identifier(128),
                "side": side,
                "quantity": unsigned_decimal,
                "price": unsigned_decimal,
                "fee": unsigned_decimal,
                "currency": currency,
                "occurred_at": timestamp,
            },
        ),
        "fill": _object_schema(
            "fill",
            {
                "fill_id": uuid,
                "order_type": _identifier(64),
                "category": _identifier(64),
                "price": unsigned_decimal,
                "avg_fill_price": unsigned_decimal,
                "currency": currency,
                "filled_at": timestamp,
            },
        ),
        "position_closed": _object_schema(
            "position_closed",
            {
                "position_id": {
                    **uuid,
                    "description": (
                        "Identifies exactly one position lifecycle, from open to close; "
                        "no two lifecycles share it. Under a NETTING account, where the "
                        "engine keeps one position id across every reopen of an instrument, "
                        "it is derived from that position id, the order that opened the "
                        "lifecycle and the instant it opened."
                    ),
                },
                "realized_pnl": decimal,
                "currency": currency,
                "opened_at": timestamp,
                "closed_at": timestamp,
            },
        ),
        "fee": _object_schema(
            "fee",
            {
                "fill_id": uuid,
                "amount": unsigned_decimal,
                "currency": currency,
                "assessed_at": timestamp,
            },
        ),
        "equity_snapshot": _object_schema(
            "equity_snapshot",
            {
                "amount": decimal,
                "currency": currency,
                "observed_at": timestamp,
                "trading_gate": {"enum": ["awaiting_release", "released"]},
                "account_inventory": {"$ref": "#/$defs/OpeningInventory"},
            },
        ),
        OPENING_RELEASE_FACT_KIND: _object_schema(
            OPENING_RELEASE_FACT_KIND,
            {
                "release_id": opening_uuid,
                "release_command_event_id": opening_uuid,
                "basis_version_digest": digest,
                "outcome": {"enum": ["acknowledged", "refused"]},
                "reason": {
                    "enum": [None, "inventory_unproven", "account_mismatch", "balance_mismatch"]
                },
                "amount": unsigned_decimal,
                "currency": currency,
                "observed_at": timestamp,
                "account_inventory": {"$ref": "#/$defs/OpeningInventory"},
            },
        ),
        "position_snapshot": _object_schema(
            "position_snapshot",
            {
                "positions": {"type": "array", "items": position_row},
                "observed_at": timestamp,
            },
        ),
        "heartbeat": _object_schema(
            "heartbeat",
            {"status": {"enum": ["online", "degraded", "offline"]}, "observed_at": timestamp},
        ),
        "period_closed": _object_schema(
            "period_closed", {"period": settlement_period, "closed_at": timestamp}
        ),
        "venue_ledger_snapshot_manifest": _object_schema(
            "venue_ledger_snapshot_manifest",
            {
                "snapshot_id": uuid,
                "venue": _identifier(128),
                "sub_account": sub_account,
                "source": {"enum": ["venue_api", "drop_copy"]},
                "watermark": _identifier(512),
                "coverage_from": timestamp,
                "observed_through": timestamp,
                "completeness": completeness,
                "balances_count": {"type": "integer", "minimum": 0},
                "positions_count": {"type": "integer", "minimum": 0},
                "fills_count": {"type": "integer", "minimum": 0},
                "fees_count": {"type": "integer", "minimum": 0},
                "cash_flows_count": {"type": "integer", "minimum": 0},
                "chunk_count": {"type": "integer", "minimum": 1, "maximum": 4096},
                "content_digest": digest,
            },
        ),
        "venue_ledger_snapshot_chunk": _object_schema(
            "venue_ledger_snapshot_chunk",
            {
                "snapshot_id": uuid,
                "chunk_index": {"type": "integer", "minimum": 0},
                "chunk_count": {"type": "integer", "minimum": 1, "maximum": 4096},
                "balances": {"type": "array", "items": balance},
                "positions": {"type": "array", "items": ledger_position},
                "fills": {"type": "array", "items": ledger_fill},
                "fees": {"type": "array", "items": ledger_fee},
                "cash_flows": {"type": "array", "items": ledger_cash_flow},
                "chunk_digest": digest,
            },
        ),
        "reconciliation_period_closed": _object_schema(
            "reconciliation_period_closed",
            {
                "period": _identifier(128),
                "period_started_at": timestamp,
                "closed_at": timestamp,
                "venue_snapshots": {
                    "type": "array",
                    "minItems": 1,
                    "items": venue_ref,
                },
            },
        ),
        "RunnerDeploymentLifecycleFact.v1": _object_schema(
            "RunnerDeploymentLifecycleFact.v1",
            {
                "occurred_at": timestamp,
                "tenant_id": non_empty,
                "mode": {"enum": ["live", "sandbox", "testnet"]},
                "runner_id": uuid,
                "deployment_instance_id": uuid,
                "deployment_spec_id": uuid,
                "deployment_spec_digest": digest,
                "generation": {"type": "integer", "minimum": 1},
                "lifecycle_state": {"enum": ["running", "paused", "stopped", "archived"]},
                "command_fingerprint": digest,
                "outcome": {"enum": ["applied", "conflict", "stale", "retry_exhausted"]},
                "observed_at": timestamp,
            },
        ),
        "RunnerRuntimeLogFact.v1": _object_schema(
            "RunnerRuntimeLogFact.v1",
            {
                "occurred_at": timestamp,
                "level": {"enum": ["DEBUG", "INFO", "WARN", "ERROR"]},
                "component": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"},
                "message": {"type": "string", "minLength": 1, "maxLength": 4096},
                "structured_fields": {
                    "type": "object",
                    "additionalProperties": {"$ref": "#/$defs/canonical_json_value"},
                },
                "correlation_id": uuid,
                "causation_id": {"oneOf": [uuid, {"type": "null"}]},
            },
        ),
    }
    definitions: dict[str, Any] = {
        "uuid": uuid,
        "digest": digest,
        "canonical_json_value": {
            "oneOf": [
                {"type": "null"},
                {"type": "boolean"},
                {"type": "integer"},
                {"type": "string"},
                {
                    "type": "array",
                    "items": {"$ref": "#/$defs/canonical_json_value"},
                },
                {
                    "type": "object",
                    "additionalProperties": {"$ref": "#/$defs/canonical_json_value"},
                },
            ]
        },
        **{f"fact_{name}": value for name, value in facts.items()},
    }
    valuation_position = {
        "instrument": _identifier(128),
        "currency": currency,
        "internal_quantity": decimal,
        "internal_avg_entry_price": unsigned_decimal,
        "internal_mark_price": unsigned_decimal,
        "venue_quantity": decimal,
        "venue_avg_entry_price": unsigned_decimal,
        "common_mark_price": unsigned_decimal,
    }
    facts["RunnerValuationCheckpointFact.v1"] = _object_schema(
        "RunnerValuationCheckpointFact.v1",
        {
            "checkpoint_id": uuid,
            "venue_snapshot_id": uuid,
            "venue": _identifier(128),
            "currency": currency,
            "venue_watermark": _identifier(512),
            "collection_started_at": timestamp,
            "observed_at": timestamp,
            "internal_equity": decimal,
            "venue_wallet_balance": decimal,
            "checkpoint_digest": digest,
            "positions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": list(valuation_position),
                    "properties": valuation_position,
                },
            },
        },
    )
    inventory_row = {
        "asset": currency,
        "internal_quantity": unsigned_decimal,
        "venue_quantity": unsigned_decimal,
        "internal_mark_price": unsigned_decimal,
        "common_mark_price": unsigned_decimal,
    }
    facts["RunnerValuationCheckpointFact.v1"]["properties"]["cash_inventory"] = {
        "type": "array",
        "minItems": 1,
        "items": {
            "type": "object",
            "additionalProperties": False,
            "required": list(inventory_row),
            "properties": inventory_row,
        },
    }
    definitions["fact_RunnerValuationCheckpointFact.v1"] = facts["RunnerValuationCheckpointFact.v1"]
    definitions[f"fact_{TERMINAL_VALUATION_KIND}"] = _terminal_valuation_schema(
        non_empty=non_empty,
        uuid=uuid,
        digest=digest,
        timestamp=timestamp,
        decimal=decimal,
        currency=currency,
        settlement_period=settlement_period,
        sub_account=sub_account,
        wallet_type=wallet_type,
        # The terminal parser takes any non-empty instrument; only the snapshot
        # row carries the identifier bound of the consumer's fact check.
        position_row={
            **position_row,
            "properties": {**position_row["properties"], "instrument": non_empty},
        },
    )
    definitions[f"fact_{ORDER_EVENT_KIND}"] = _order_event_schema(
        uuid=uuid,
        timestamp=timestamp,
        currency=currency,
        decimal=decimal,
        unsigned_decimal=unsigned_decimal,
        positive_decimal=positive_decimal,
        side=side,
    )
    definitions[f"fact_{FILL_CORRECTION_KIND}"] = _fill_correction_schema(
        uuid=uuid,
        timestamp=timestamp,
        currency=currency,
        decimal=decimal,
        unsigned_decimal=unsigned_decimal,
        positive_decimal=positive_decimal,
        side=side,
    )
    facts[OPENING_RELEASE_FACT_KIND]["allOf"] = [
        {
            "if": {"properties": {"outcome": {"const": "acknowledged"}}},
            "then": {
                "properties": {
                    "reason": {"type": "null"},
                    "account_inventory": {
                        "properties": {
                            "inventory_complete": {"const": True},
                            "observations": {
                                "properties": {
                                    name: {"properties": {"rows": {"type": "array", "maxItems": 0}}}
                                    for name in ("positions", "ordinary_orders")
                                }
                            },
                        }
                    },
                }
            },
            "else": {"properties": {"reason": {"type": "string"}}},
        }
    ]
    facts[OPENING_RELEASE_FACT_KIND]["properties"]["event_id"] = {
        **uuid,
        "not": {"const": "00000000-0000-0000-0000-000000000000"},
    }
    inventory_schema = OpeningInventory.model_json_schema()
    definitions.update(inventory_schema.pop("$defs"))
    definitions["OpeningInventory"] = inventory_schema
    facts["execution_fill"]["properties"]["fee_currency"] = currency
    facts["execution_fill"]["properties"]["fee"] = decimal
    facts["fee"]["properties"]["amount"] = decimal
    ledger_fill["properties"]["fee_currency"] = currency
    ledger_fill["properties"]["fee"] = decimal
    ledger_fee["properties"]["amount"] = decimal
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "custos://gateway-contract/v1/runner_fact_batch_v1.schema.json",
        "x-contract-id": CONTRACT_ID,
        "x-contract-revision": CONTRACT_REVISION,
        "title": "Custos RunnerFactBatchV1",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "schema_version",
            "batch_id",
            "tenant_id",
            "trading_mode",
            "runner_id",
            "deployment_instance_id",
            "deployment_spec_id",
            "deployment_spec_digest",
            "generation",
            "strategy_id",
            "capability_version_id",
            "capability_version",
            "capability_manifest_digest",
            "key_id",
            "emitted_at",
            "source_seq_start",
            "source_seq_end",
            "payload_digest",
            "facts",
            "signature",
        ],
        "properties": {
            "schema_version": {"const": RUNNER_FACT_SCHEMA_VERSION},
            "batch_id": uuid,
            "tenant_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 64,
                "pattern": r"^[A-Za-z0-9_-]+$",
            },
            "trading_mode": {"enum": ["live", "sandbox", "testnet"]},
            "runner_id": uuid,
            "deployment_instance_id": uuid,
            "deployment_spec_id": uuid,
            "deployment_spec_digest": digest,
            "generation": {"type": "integer", "minimum": 1},
            "strategy_id": uuid,
            "capability_version_id": uuid,
            "capability_version": {"type": "integer", "minimum": 1},
            "capability_manifest_digest": digest,
            "key_id": non_empty,
            "emitted_at": timestamp,
            "source_seq_start": {"type": "integer", "minimum": 1},
            "source_seq_end": {"type": "integer", "minimum": 1},
            "payload_digest": digest,
            "facts": {
                "type": "array",
                "minItems": 1,
                "maxItems": 512,
                "items": {
                    "oneOf": [
                        {"$ref": f"#/$defs/fact_{kind}"} for kind in RUNNER_FACT_KIND_PROJECTORS
                    ]
                },
            },
            "signature": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{86}$"},
        },
        "$defs": definitions,
        "x-custos-invariants": {
            "subject": "crucible.runner.fact.v1.{tenant_id}.{runner_id}.{trading_mode}",
            "stream_identity_fields": [
                "tenant_id",
                "trading_mode",
                "runner_id",
                "deployment_instance_id",
            ],
            "signed_fencing_fields": [
                "deployment_spec_id",
                "deployment_spec_digest",
                "generation",
            ],
            "sequence_rule": "facts[i].seq == source_seq_start + i",
            "generation_resets_sequence": False,
            "signing_domain_base64": base64.b64encode(RUNNER_FACT_SIGNING_DOMAIN).decode("ascii"),
            "signing_header_fields": list(RUNNER_FACT_SIGNING_HEADER_FIELDS),
            "signing_header_excluded_batch_fields": ["facts", "signature"],
            "payload_digest_formula": "sha256(canonical_json(facts))",
            "signing_preimage_formula": "DOMAIN || canonical_json(header)",
            "canonicalization": {
                "encoding": "UTF-8",
                "object_member_order": "ascending Unicode code point order",
                "array_order": "preserved",
                "item_separator": ",",
                "key_value_separator": ":",
                "whitespace": "none",
                "ensure_ascii": False,
                "allow_nan": False,
                "binary_float_allowed": False,
                "number_policy": "JSON integer or canonical decimal string",
                "string_escaping": (
                    "JSON-escape control characters, quotation mark, and reverse solidus; "
                    "emit all other Unicode as UTF-8"
                ),
                "trailing_newline": False,
            },
        },
    }


def _terminal_valuation_schema(
    *,
    non_empty: dict[str, Any],
    uuid: dict[str, Any],
    digest: dict[str, Any],
    timestamp: dict[str, Any],
    decimal: dict[str, Any],
    currency: dict[str, Any],
    settlement_period: dict[str, Any],
    sub_account: dict[str, Any],
    wallet_type: dict[str, Any],
    position_row: dict[str, Any],
) -> dict[str, Any]:
    null = {"type": "null"}
    generation = {"type": "integer", "minimum": 1}
    reason = {"enum": list(TERMINAL_VALUATION_REASON_CODES)}
    account_scope = {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "venue",
            "credential_scope_id",
            "credential_scope_digest",
            "sub_account",
            "wallet_type",
        ],
        "properties": {
            "venue": non_empty,
            "credential_scope_id": uuid,
            "credential_scope_digest": digest,
            "sub_account": sub_account,
            "wallet_type": {"oneOf": [wallet_type, null]},
        },
    }
    equity = {
        "type": "object",
        "additionalProperties": False,
        "required": ["amount", "currency"],
        "properties": {"amount": decimal, "currency": currency},
    }
    prior_equity = {
        "type": "object",
        "additionalProperties": False,
        "required": ["event_id", "seq", "amount", "currency", "observed_at"],
        "properties": {
            "event_id": uuid,
            "seq": generation,
            "amount": decimal,
            "currency": currency,
            "observed_at": timestamp,
        },
    }
    positions = {"type": "array", "items": position_row}
    schema = _object_schema(
        TERMINAL_VALUATION_KIND,
        {
            "tenant_id": {"type": "string", "pattern": r"^[A-Za-z0-9_-]+$"},
            "mode": {"enum": ["live", "sandbox", "testnet"]},
            "runner_id": uuid,
            "deployment_instance_id": uuid,
            "deployment_spec_id": uuid,
            "deployment_spec_digest": digest,
            "generation": generation,
            "issuer_key_id": non_empty,
            "command_fingerprint": digest,
            "closes_generation": {"oneOf": [generation, null]},
            "outcome": {"enum": ["confirmed", "valuation_unconfirmed"]},
            "reason_code": {"oneOf": [reason, null]},
            "account_scope": account_scope,
            "valuation_source": {"enum": ["venue_account", "simulated_account"]},
            "position_policy": {"enum": ["flatten", "preserve"]},
            "period": {"oneOf": [settlement_period, null]},
            "stop_requested_at": timestamp,
            "valuation_observed_at": {"oneOf": [timestamp, null]},
            "marks_oldest_at": {"oneOf": [timestamp, null]},
            "stop_effective_at": {"oneOf": [timestamp, null]},
            "equity": {"oneOf": [equity, null]},
            "open_positions": {"oneOf": [positions, null]},
            "prior_equity": {"oneOf": [prior_equity, null]},
            "valuation_digest": digest,
        },
    )

    def when(condition: dict[str, Any], then: dict[str, Any]) -> dict[str, Any]:
        return {
            "if": {"required": list(condition), "properties": condition},
            "then": {"properties": then},
        }

    confirmed = {"outcome": {"const": "confirmed"}}
    no_open_positions = {"open_positions": {"maxItems": 0}}
    schema["allOf"] = [
        when(
            confirmed,
            {
                "reason_code": null,
                "closes_generation": generation,
                "period": settlement_period,
                "valuation_observed_at": timestamp,
                "stop_effective_at": timestamp,
                "equity": equity,
                "open_positions": positions,
                "prior_equity": prior_equity,
            },
        ),
        when(
            {"outcome": {"const": "valuation_unconfirmed"}},
            {
                "reason_code": reason,
                "period": null,
                "valuation_observed_at": null,
                "marks_oldest_at": null,
                "equity": null,
                "open_positions": null,
            },
        ),
        when({**confirmed, "position_policy": {"const": "flatten"}}, no_open_positions),
        # Without any price read there is no mark watermark, and so no position.
        when({**confirmed, "marks_oldest_at": null}, no_open_positions),
        when(
            {"reason_code": {"const": "no_prior_running_generation"}},
            {"closes_generation": null},
        ),
    ]
    return schema


# Each native quantity of an order fact and the base-asset quantity it becomes.
_BASE_OF = {
    "quantity": "base_quantity",
    "requested_quantity": "requested_base_quantity",
    "voided_quantity": "voided_base_quantity",
    "leaves_quantity_after": "leaves_base_quantity_after",
}
_NATIVE_UNIT = "in the venue's own quantity units"
_BASE_UNIT = "in base-asset units: exactly the native quantity times quantity_multiplier"


def _wire_fields(fields: frozenset[str]) -> set[str]:
    return set(fields) | {_BASE_OF[name] for name in fields if name in _BASE_OF}


def _order_event_schema(
    *,
    uuid: dict[str, Any],
    timestamp: dict[str, Any],
    currency: dict[str, Any],
    decimal: dict[str, Any],
    unsigned_decimal: dict[str, Any],
    positive_decimal: dict[str, Any],
    side: dict[str, Any],
) -> dict[str, Any]:
    def native(description: str) -> dict[str, Any]:
        return {**positive_decimal, "description": f"{description}, {_NATIVE_UNIT}"}

    def base(description: str, schema: dict[str, Any] = positive_decimal) -> dict[str, Any]:
        return {**schema, "description": f"{description}, {_BASE_UNIT}"}

    order_id = _identifier(256)
    fields: dict[str, Any] = {
        "order_event": {"enum": list(ORDER_EVENTS)},
        "client_order_id": order_id,
        "source_event_id": {
            **uuid,
            "description": (
                "The engine event this fact records; the two facts of one fill void "
                "carry the same value"
            ),
        },
        "occurred_at": timestamp,
        "instrument": _identifier(128),
        "side": side,
        "order_type": {"enum": list(ORDER_TYPES)},
        "time_in_force": {"enum": list(ORDER_TIME_IN_FORCE)},
        "reduce_only": {"type": "boolean"},
        "order_purpose": {"enum": list(ORDER_PURPOSES)},
        "execution_relation": {"enum": list(ORDER_EXECUTION_RELATIONS)},
        "attribution_source": {"enum": list(ORDER_ATTRIBUTION_SOURCES)},
        "signal_id": uuid,
        "unattributed_reason": {"enum": list(ORDER_UNATTRIBUTED_REASONS)},
        "derived_signal_fact_id": uuid,
        "closes_signal_id": uuid,
        "parent_client_order_id": order_id,
        "retry_of_client_order_id": order_id,
        "replaces_client_order_id": order_id,
        "exec_spawn_id": order_id,
        "order_list_id": order_id,
        "venue_parent_order_id": order_id,
        "contingency_type": {"enum": list(ORDER_CONTINGENCY_TYPES)},
        "quantity": native("The confirmed order quantity"),
        "base_quantity": base("The confirmed order quantity"),
        "quantity_multiplier": {
            **positive_decimal,
            "description": "The multiplier from the venue's quantity units to base-asset units",
        },
        "limit_price": unsigned_decimal,
        "trigger_price": unsigned_decimal,
        "requested_values_known": {
            "type": "boolean",
            "description": (
                "Whether the refused request's values are known. When true, a requested "
                "value left out was not part of the request; when false, none is given"
            ),
        },
        "requested_quantity": native("The quantity a refused amendment asked for"),
        "requested_base_quantity": base("The quantity a refused amendment asked for"),
        "requested_limit_price": unsigned_decimal,
        "requested_trigger_price": unsigned_decimal,
        "reason_code": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{0,63}$"},
        "last_trigger_price": unsigned_decimal,
        "voided_venue_trade_id": _identifier(256),
        "correction_id": _identifier(256),
        "voided_quantity": native("The fill's cumulative voided quantity"),
        "voided_base_quantity": base("The fill's cumulative voided quantity"),
        "is_reopened": {"type": "boolean"},
        "from_reconciliation": {"type": "boolean"},
        "order_status_after": {
            "enum": list(ORDER_STATUS_AFTER_VOID),
            "description": "The order's coarse state once the engine applied the void",
        },
        "leaves_quantity_after": {
            **unsigned_decimal,
            "description": f"What the order may still fill, {_NATIVE_UNIT}",
        },
        "leaves_base_quantity_after": base("What the order may still fill", unsigned_decimal),
        "commission_voided": {
            **decimal,
            "description": "The fill's cumulative commission reversal, with the fill's sign",
        },
        "commission_voided_currency": currency,
        "fill_commission": {
            **decimal,
            "description": "What the voided fill charged; absent when it charged nothing",
        },
        "fill_commission_currency": currency,
    }
    common = ["order_event", "client_order_id", "source_event_id", "occurred_at"]
    schema = _object_schema(ORDER_EVENT_KIND, fields)
    schema["required"] = ["kind", "event_id", "seq", *common]
    every = set(fields) - set(common)
    creation = ["initialized", "refused"]

    def when(condition: dict[str, Any], then: dict[str, Any], required: list[str]) -> dict:
        return {"if": {"required": required, "properties": condition}, "then": then}

    rules: list[dict[str, Any]] = []
    for event in ORDER_EVENTS:
        required, optional = ORDER_EVENT_FIELDS[event]
        wired_required = sorted(_wire_fields(required))
        allowed = _wire_fields(required | optional)
        rules.append(
            when(
                {"order_event": {"const": event}},
                {
                    **({"required": wired_required} if wired_required else {}),
                    "properties": {name: False for name in sorted(every - allowed)},
                },
                ["order_event"],
            )
        )
    for order_type, (limit, trigger, _, _) in ORDER_PRICE_RULES.items():
        then: dict[str, Any] = {}
        needed = [
            field
            for field, rule in (("limit_price", limit), ("trigger_price", trigger))
            if rule == "required"
        ]
        if needed:
            then["required"] = needed
        absent = [
            field
            for field, rule in (("limit_price", limit), ("trigger_price", trigger))
            if rule == "absent"
        ]
        if absent:
            then["properties"] = {field: False for field in absent}
        rules.append(
            when(
                {"order_event": {"enum": creation}, "order_type": {"const": order_type}},
                then,
                ["order_event", "order_type"],
            )
        )
    protective = {"enum": ["protective_stop", "take_profit"]}
    for condition, required_link, links in (
        ({"attribution_source": {"const": "order_tag"}}, "signal_id", None),
        (
            {"attribution_source": {"const": "derived"}, "order_purpose": {"not": protective}},
            "derived_signal_fact_id",
            None,
        ),
        (
            {"attribution_source": {"const": "derived"}, "order_purpose": protective},
            "unattributed_reason",
            {"unattributed_reason": {"const": "legacy_without_signal"}},
        ),
        ({"attribution_source": {"const": "none"}}, "unattributed_reason", None),
    ):
        others = {"signal_id", "derived_signal_fact_id", "unattributed_reason"} - {required_link}
        rules.append(
            when(
                {"order_event": {"enum": creation}, **condition},
                {
                    "required": [required_link],
                    "properties": {
                        **{name: False for name in sorted(others)},
                        **(links or {}),
                    },
                },
                ["order_event", *condition],
            )
        )
    requested = ["requested_quantity", "requested_limit_price", "requested_trigger_price"]
    rules.append(
        when(
            {"requested_values_known": {"const": False}},
            {
                "properties": {
                    name: False
                    for name in [*requested, "requested_base_quantity", "quantity_multiplier"]
                }
            },
            ["requested_values_known"],
        )
    )
    rules.append(
        when(
            {"requested_values_known": {"const": True}},
            {"anyOf": [{"required": [name]} for name in requested]},
            ["requested_values_known"],
        )
    )
    rules.append(
        when(
            {"order_event": {"enum": ["modify_refused", "modify_rejected"]}},
            {"dependentRequired": {"quantity_multiplier": ["requested_quantity"]}},
            ["order_event"],
        )
    )
    rules.append(
        when(
            {"order_status_after": {"const": "voided"}},
            {
                "properties": {
                    "leaves_quantity_after": {"const": "0"},
                    "leaves_base_quantity_after": {"const": "0"},
                }
            },
            ["order_status_after"],
        )
    )
    schema["dependentRequired"] = {
        **{native_name: [base_name] for native_name, base_name in _BASE_OF.items()},
        **{base_name: [native_name] for native_name, base_name in _BASE_OF.items()},
        "requested_quantity": ["requested_base_quantity", "quantity_multiplier"],
        "commission_voided": ["commission_voided_currency"],
        "commission_voided_currency": ["commission_voided"],
        "fill_commission": ["fill_commission_currency"],
        "fill_commission_currency": ["fill_commission"],
    }
    schema["allOf"] = rules
    return schema


def _fill_correction_schema(
    *,
    uuid: dict[str, Any],
    timestamp: dict[str, Any],
    currency: dict[str, Any],
    decimal: dict[str, Any],
    unsigned_decimal: dict[str, Any],
    positive_decimal: dict[str, Any],
    side: dict[str, Any],
) -> dict[str, Any]:
    optional = frozenset(
        {
            "position_id",
            "commission_voided",
            "commission_voided_currency",
            "fill_commission",
            "fill_commission_currency",
        }
    )
    schema = _object_schema(
        FILL_CORRECTION_KIND,
        {
            "fill_id": {**uuid, "description": "The settlement fill this correction reverses"},
            "venue": _identifier(128),
            "voided_venue_trade_id": _identifier(256),
            "instrument": _identifier(128),
            "order_side": side,
            "last_px": unsigned_decimal,
            "position_id": {
                **uuid,
                "description": (
                    "The position lifecycle the voided fill belongs to, named the way "
                    "position_closed names it; absent when the runner cannot tell"
                ),
            },
            "source_event_id": {
                **uuid,
                "description": "The engine void this fact records, shared with its order event",
            },
            "correction_id": _identifier(256),
            "voided_quantity": {
                **positive_decimal,
                "description": f"The fill's cumulative voided quantity, {_NATIVE_UNIT}",
            },
            "voided_base_quantity": {
                **positive_decimal,
                "description": f"The fill's cumulative voided quantity, {_BASE_UNIT}",
            },
            "quantity_multiplier": positive_decimal,
            "commission_voided": decimal,
            "commission_voided_currency": currency,
            "fill_commission": decimal,
            "fill_commission_currency": currency,
            "is_reopened": {"type": "boolean"},
            "from_reconciliation": {"type": "boolean"},
            "occurred_at": timestamp,
        },
        optional=optional,
    )
    schema["dependentRequired"] = {
        "commission_voided": ["commission_voided_currency"],
        "commission_voided_currency": ["commission_voided"],
        "fill_commission": ["fill_commission_currency"],
        "fill_commission_currency": ["fill_commission"],
    }
    return schema


def _scope(spec_id: UUID, spec_digest: str, instance_id: UUID = INSTANCE_ID) -> dict[str, Any]:
    return {
        "trading_mode": MODE,
        "deployment_instance_id": str(instance_id),
        "deployment_spec_id": str(spec_id),
        "deployment_spec_digest": spec_digest,
        "strategy_id": str(STRATEGY_ID),
    }


def _capability_manifest(
    spec_id: UUID,
    spec_digest: str,
    *,
    instance_id: UUID = INSTANCE_ID,
    lineage: bool = False,
    opening_release: bool = False,
) -> dict[str, Any]:
    """The capability on the current shape. The canonical manifest declares
    neither order lineage nor fill correction: those flags are an operator's
    choice per deployment, never a template default."""

    base = _scope(spec_id, spec_digest, instance_id)
    projectors, contracts = runner_fact_capability_shape(
        order_lineage=lineage, fill_correction=lineage, opening_release=opening_release
    )
    return {
        "schema_version": 1,
        "agent_version": "fixture-v1",
        "runtime": dict(RUNTIME),
        "contract": "custos.runner_fact.capability.v1",
        "closed_fact_union": True,
        "unknown_fact_kind": "terminal_unsupported_contract",
        "fact_kind_projectors": projectors,
        "runner_fact_contracts": contracts,
        "settlement_scope_bindings": [dict(base)],
        "risk_scope_bindings": [
            {
                **base,
                "resource_type": "deployment_instance",
                "resource_id": str(instance_id),
            }
        ],
        "reconciliation_scope_bindings": [
            {
                **base,
                "source_policy_digest": POLICY_DIGEST,
                "required_venues": [{"venue": "BINANCE", "ledger_source": "venue_api"}],
            }
        ],
        "health_scope_bindings": [{**base, "expected_cadence_seconds": 30, "grace_seconds": 10}],
        "deployment_lifecycle_scope_bindings": [dict(base)],
    }


def _capability_receipt(
    manifest: dict[str, Any], capability_id: UUID, key_id: str, public_key: bytes
) -> dict[str, Any]:
    bindings = normalize_capability_scope_bindings(manifest)
    return {
        "schema_version": 1,
        "tenant_id": TENANT_ID,
        "runner_id": str(RUNNER_ID),
        "capability_version_id": str(capability_id),
        "capability_version": 1,
        "manifest_digest": _sha256(_canonical(manifest)),
        "key_id": key_id,
        "key_version": 1,
        "algorithm": "ed25519",
        "public_key_digest": _sha256(public_key),
        "binding_status": "validated",
        "binding_evidence_digest": capability_binding_evidence_digest(
            TENANT_ID, RUNNER_ID, bindings
        ),
        "capability_manifest": manifest,
        "scope_bindings": capability_scope_binding_values(bindings),
    }


def _inventory(manifest_digest: str, generation: int) -> dict[str, Any]:
    authority = RunnerFactAuthority(
        tenant_id=TENANT_ID,
        trading_mode=MODE,
        runner_id=RUNNER_ID,
        deployment_instance_id=INSTANCE_ID,
        deployment_spec_id=SPEC_ID,
        deployment_spec_digest=SPEC_DIGEST,
        generation=generation,
        strategy_id=STRATEGY_ID,
        capability_version_id=CAPABILITY_ID,
        capability_version=1,
        capability_manifest_digest=manifest_digest,
    )
    return unavailable_opening_inventory(authority, "binance")


def _facts(manifest_digest: str) -> list[dict[str, Any]]:
    fill_id = UUID("70000000-0000-4000-8000-000000000007")
    snapshot_id = UUID("71000000-0000-4000-8000-000000000007")
    timestamp = "2026-07-15T07:59:00Z"
    correlation_id = UUID("73000000-0000-4000-8000-000000000007")
    runtime_log_identity = {
        "level": "WARN",
        "component": "local_cap",
        "message": "risk-increasing order denied by verified runner policy",
        "structured_fields": {
            "reason_code": "runner_cap_exceeded",
            "policy_digest": POLICY_DIGEST,
        },
        "correlation_id": str(correlation_id),
        "causation_id": None,
    }
    facts = [
        execution_fill(
            event_id=UUID("80000000-0000-4000-8000-000000000001"),
            venue="BINANCE",
            venue_trade_id="trade-1",
            client_order_id="client-1",
            venue_order_id="venue-order-1",
            instrument="BTC-USDT",
            side="buy",
            quantity="0.01",
            price="60000",
            fee="0.6",
            currency="USDT",
            occurred_at=timestamp,
        ),
        settlement_fill(
            event_id=UUID("80000000-0000-4000-8000-000000000002"),
            fill_id=fill_id,
            order_type="market",
            category="taker",
            price="60000",
            avg_fill_price="60000",
            currency="USDT",
            filled_at=timestamp,
        ),
        position_closed(
            event_id=UUID("80000000-0000-4000-8000-000000000003"),
            position_id=UUID("72000000-0000-4000-8000-000000000007"),
            realized_pnl="12.5",
            currency="USDT",
            opened_at="2026-07-15T07:00:00Z",
            closed_at=timestamp,
        ),
        settlement_fee(
            event_id=UUID("80000000-0000-4000-8000-000000000004"),
            fill_id=fill_id,
            amount="0.6",
            currency="USDT",
            assessed_at=timestamp,
        ),
        settlement_period_closed(
            event_id=UUID("80000000-0000-4000-8000-000000000005"),
            period="2026-07",
            closed_at=EMITTED_AT,
        ),
        equity_snapshot(
            event_id=UUID("80000000-0000-4000-8000-000000000006"),
            amount="10012.5",
            currency="USDT",
            observed_at=timestamp,
            trading_gate="awaiting_release",
            account_inventory=_inventory(manifest_digest, 7),
        ),
        position_snapshot(
            event_id=UUID("80000000-0000-4000-8000-000000000007"),
            positions=[
                {
                    "instrument": "BTC-USDT",
                    "quantity": "0.01",
                    "mark_price": "60000",
                    "currency": "USDT",
                }
            ],
            observed_at=timestamp,
        ),
        heartbeat(
            event_id=UUID("80000000-0000-4000-8000-000000000008"),
            status="online",
            observed_at=timestamp,
        ),
        {
            "kind": "RunnerRuntimeLogFact.v1",
            "event_id": str(
                runner_fact_event_id(
                    "runtime_log",
                    TENANT_ID,
                    MODE,
                    RUNNER_ID,
                    INSTANCE_ID,
                    correlation_id,
                    _sha256(_canonical(runtime_log_identity)),
                )
            ),
            "occurred_at": timestamp,
            **runtime_log_identity,
        },
    ]
    ledger = venue_ledger_snapshot_facts(
        snapshot_id=snapshot_id,
        venue="BINANCE",
        sub_account=None,
        source="venue_api",
        watermark="ledger-1",
        coverage_from="2026-07-15T07:00:00Z",
        observed_through=timestamp,
        completeness={
            "balances_complete": True,
            "positions_complete": True,
            "fills_complete": True,
            "fees_complete": True,
            "cash_flows_complete": True,
        },
        balances=[
            {
                "wallet_type": "spot",
                "sub_account": None,
                "asset": "USDT",
                "currency": "USDT",
                "total": "10012.5",
                "available": "9412.5",
            },
            {
                "wallet_type": "spot",
                "sub_account": "payout",
                "asset": "USDT",
                "currency": "USDT",
                "total": "250",
                "available": "250",
            },
        ],
        positions=[],
        fills=[],
        fees=[],
        cash_flows=[
            {
                "cash_flow_id": "transfer-1",
                "kind": "sub_account_transfer",
                "from": {"wallet_type": "spot", "sub_account": None},
                "to": {"wallet_type": "spot", "sub_account": "payout"},
                "counterparty_uid": None,
                "currency": "USDT",
                "amount": "300",
                "fee": "0",
                "fee_currency": "USDT",
                "occurred_at": "2026-07-15T07:20:00Z",
                "external_reference": None,
                "destination": None,
            },
            {
                "cash_flow_id": "uid-out-1",
                "kind": "uid_transfer_out",
                "from": {"wallet_type": "spot", "sub_account": "payout"},
                "to": None,
                "counterparty_uid": "100200300",
                "currency": "USDT",
                "amount": "20",
                "fee": "0",
                "fee_currency": "USDT",
                "occurred_at": "2026-07-15T07:30:00Z",
                "external_reference": None,
                "destination": None,
            },
            {
                "cash_flow_id": "withdraw-1",
                "kind": "withdrawal",
                "from": {"wallet_type": "spot", "sub_account": "payout"},
                "to": None,
                "counterparty_uid": None,
                "currency": "USDT",
                "amount": "30",
                "fee": "1",
                "fee_currency": "USDT",
                "occurred_at": "2026-07-15T07:40:00Z",
                "external_reference": "0x5f1e0000000000000000000000000000000000000000000000000000000000aa",
                "destination": {
                    "address": "0x00000000000000000000000000000000000000b1",
                    "network": "ETH",
                    "memo": None,
                },
            },
        ],
    )
    facts.extend(ledger)
    facts.append(
        reconciliation_period_closed(
            event_id=UUID("80000000-0000-4000-8000-000000000012"),
            period="20260715T070000Z_20260715T080000Z",
            period_started_at="2026-07-15T07:00:00Z",
            closed_at=EMITTED_AT,
            venue_snapshots=[{"venue": "BINANCE", "snapshot_id": snapshot_id}],
        )
    )
    facts.append(
        _lifecycle_fact(
            generation=7,
            lifecycle_state="running",
            command_fingerprint=COMMAND_FINGERPRINT,
            observed_at=timestamp,
        )
    )
    facts.append(
        valuation_checkpoint(
            event_id=UUID("80000000-0000-4000-8000-000000000014"),
            checkpoint_id=UUID("80000000-0000-4000-8000-000000000015"),
            venue_snapshot_id=snapshot_id,
            venue="BINANCE",
            currency="USDT",
            venue_watermark="ledger-1",
            collection_started_at=timestamp,
            observed_at=timestamp,
            internal_equity="10012.5",
            venue_wallet_balance="10012.5",
            positions=[],
        )
    )
    # The terminal valuation must close its own stop batch; the stop-boundary
    # asset carries it, and the closed union is asserted across both assets.
    single_batch = set(runner_fact_capability_shape()[0]) - {TERMINAL_VALUATION_KIND}
    if single_batch != {fact["kind"] for fact in facts}:
        raise RuntimeError("golden does not contain the single-batch RunnerFact kind union")
    return facts


def _lifecycle_fact(
    *, generation: int, lifecycle_state: str, command_fingerprint: str, observed_at: str
) -> dict[str, Any]:
    return {
        "kind": "RunnerDeploymentLifecycleFact.v1",
        "event_id": str(
            command_lifecycle_event_id(
                tenant_id=TENANT_ID,
                trading_mode=MODE,
                runner_id=RUNNER_ID,
                deployment_instance_id=INSTANCE_ID,
                deployment_spec_id=SPEC_ID,
                deployment_spec_digest=SPEC_DIGEST,
                generation=generation,
                lifecycle_state=lifecycle_state,
                command_fingerprint=command_fingerprint,
                outcome="applied",
            )
        ),
        "occurred_at": observed_at,
        "tenant_id": TENANT_ID,
        "mode": MODE,
        "runner_id": str(RUNNER_ID),
        "deployment_instance_id": str(INSTANCE_ID),
        "deployment_spec_id": str(SPEC_ID),
        "deployment_spec_digest": SPEC_DIGEST,
        "generation": generation,
        "lifecycle_state": lifecycle_state,
        "command_fingerprint": command_fingerprint,
        "outcome": "applied",
        "observed_at": observed_at,
    }


def _terminal_boundary(
    golden: dict[str, Any],
    *,
    capability_manifest_digest: str,
    identity: RunnerFactIdentity,
) -> list[dict[str, Any]]:
    """A flatten stop in the month after the golden's close, valued at the boundary."""

    running_generation = golden["generation"]
    stop_generation = running_generation + 1
    run_batch = _batch(
        facts=[
            equity_snapshot(
                event_id=UUID("81000000-0000-4000-8000-000000000001"),
                amount="10050",
                currency="USDT",
                observed_at="2026-08-14T09:59:30Z",
                trading_gate="awaiting_release",
                account_inventory=_inventory(capability_manifest_digest, running_generation),
            )
        ],
        batch_id=TERMINAL_RUN_BATCH_ID,
        emitted_at="2026-08-14T10:00:00Z",
        source_seq_start=golden["source_seq_end"] + 1,
        spec_id=SPEC_ID,
        spec_digest=SPEC_DIGEST,
        generation=running_generation,
        capability_id=CAPABILITY_ID,
        capability_manifest_digest=capability_manifest_digest,
        identity=identity,
    )
    prior = run_batch["facts"][-1]
    stop_authority = RunnerFactAuthority(
        tenant_id=TENANT_ID,
        trading_mode=MODE,
        runner_id=RUNNER_ID,
        deployment_instance_id=INSTANCE_ID,
        deployment_spec_id=SPEC_ID,
        deployment_spec_digest=SPEC_DIGEST,
        generation=stop_generation,
        strategy_id=STRATEGY_ID,
        capability_version_id=CAPABILITY_ID,
        capability_version=1,
        capability_manifest_digest=capability_manifest_digest,
    )
    stop_batch = _batch(
        facts=[
            _lifecycle_fact(
                generation=stop_generation,
                lifecycle_state="stopped",
                command_fingerprint=STOP_COMMAND_FINGERPRINT,
                observed_at="2026-08-14T10:05:01Z",
            ),
            terminal_valuation(
                authority=stop_authority,
                issuer_key_id=identity.key_id,
                command_fingerprint=STOP_COMMAND_FINGERPRINT,
                closes_generation=running_generation,
                outcome="confirmed",
                reason_code=None,
                account_scope={
                    "venue": "BINANCE",
                    "credential_scope_id": CREDENTIAL_SCOPE_ID,
                    "credential_scope_digest": CREDENTIAL_SCOPE_DIGEST,
                    "sub_account": None,
                    "wallet_type": "spot",
                },
                valuation_source="simulated_account",
                position_policy="flatten",
                stop_requested_at="2026-08-14T10:05:00Z",
                valuation_observed_at="2026-08-14T10:05:00.500Z",
                marks_oldest_at=None,
                stop_effective_at="2026-08-14T10:05:00.800Z",
                equity={"amount": "10060", "currency": "USDT"},
                open_positions=[],
                prior_equity={
                    "event_id": prior["event_id"],
                    "seq": prior["seq"],
                    "amount": prior["amount"],
                    "currency": prior["currency"],
                    "observed_at": prior["observed_at"],
                },
            ),
        ],
        batch_id=TERMINAL_STOP_BATCH_ID,
        emitted_at="2026-08-14T10:05:02Z",
        source_seq_start=run_batch["source_seq_end"] + 1,
        spec_id=SPEC_ID,
        spec_digest=SPEC_DIGEST,
        generation=stop_generation,
        capability_id=CAPABILITY_ID,
        capability_manifest_digest=capability_manifest_digest,
        identity=identity,
    )
    return [run_batch, stop_batch]


def _batch(
    *,
    facts: list[dict[str, Any]],
    batch_id: UUID,
    emitted_at: str,
    source_seq_start: int,
    spec_id: UUID,
    spec_digest: str,
    generation: int,
    capability_id: UUID,
    capability_manifest_digest: str,
    identity: RunnerFactIdentity,
    instance_id: UUID = INSTANCE_ID,
) -> dict[str, Any]:
    sequenced = [{**fact, "seq": source_seq_start + offset} for offset, fact in enumerate(facts)]
    source_seq_end = source_seq_start + len(sequenced) - 1
    signing_header = runner_fact_signing_header(
        {
            "schema_version": RUNNER_FACT_SCHEMA_VERSION,
            "batch_id": str(batch_id),
            "tenant_id": TENANT_ID,
            "trading_mode": MODE,
            "runner_id": str(RUNNER_ID),
            "deployment_instance_id": str(instance_id),
            "deployment_spec_id": str(spec_id),
            "deployment_spec_digest": spec_digest,
            "generation": generation,
            "strategy_id": str(STRATEGY_ID),
            "capability_version_id": str(capability_id),
            "capability_version": 1,
            "capability_manifest_digest": capability_manifest_digest,
            "key_id": identity.key_id,
            "emitted_at": emitted_at,
            "source_seq_start": source_seq_start,
            "source_seq_end": source_seq_end,
            "payload_digest": _sha256(_canonical(sequenced)),
        }
    )
    return {
        **signing_header,
        "facts": sequenced,
        "signature": identity.sign_batch_payload(_canonical(signing_header)),
    }


def _lineage(identity: RunnerFactIdentity) -> dict[str, Any]:
    """One order through its life on a capability that declares order lineage and
    fill correction: created, submitted, amended, filled, then part of its one
    fill voided, recorded both as the order event and as the settlement
    correction of the signed fill."""

    manifest = _capability_manifest(
        SPEC_ID, SPEC_DIGEST, instance_id=LINEAGE_INSTANCE_ID, lineage=True
    )
    manifest_digest = _sha256(_canonical(manifest))
    authority = RunnerFactAuthority(
        tenant_id=TENANT_ID,
        trading_mode=MODE,
        runner_id=RUNNER_ID,
        deployment_instance_id=LINEAGE_INSTANCE_ID,
        deployment_spec_id=SPEC_ID,
        deployment_spec_digest=SPEC_DIGEST,
        generation=1,
        strategy_id=STRATEGY_ID,
        capability_version_id=LINEAGE_CAPABILITY_ID,
        capability_version=1,
        capability_manifest_digest=manifest_digest,
    )
    order = "O-20260715-0001"
    signal = "a3000000-0000-4000-8000-000000000001"

    def event(name: str, source: str, at: str, **fields: Any) -> dict[str, Any]:
        return order_event_fact(
            authority,
            order_event=name,
            client_order_id=order,
            source_event_id=source,
            occurred_at=at,
            **fields,
        )

    void_source = "a4000000-0000-4000-8000-000000000005"
    void = {
        "voided_quantity": "40",
        "quantity_multiplier": "0.01",
        "is_reopened": True,
        "from_reconciliation": False,
        "commission_voided": "0.24",
        "commission_voided_currency": "USDT",
        "fill_commission": "0.6",
        "fill_commission_currency": "USDT",
    }
    facts = [
        event(
            "initialized",
            "a4000000-0000-4000-8000-000000000001",
            "2026-07-15T07:58:00Z",
            instrument="BTCUSDT-PERP.BINANCE",
            side="buy",
            order_type="limit",
            time_in_force="gtc",
            reduce_only=False,
            order_purpose="entry",
            execution_relation="original",
            attribution_source="order_tag",
            signal_id=signal,
            quantity="100",
            quantity_multiplier="0.01",
            limit_price="60000",
        ),
        event("submitted", "a4000000-0000-4000-8000-000000000002", "2026-07-15T07:58:00.010Z"),
        event(
            "updated",
            "a4000000-0000-4000-8000-000000000003",
            "2026-07-15T07:58:30Z",
            quantity="100",
            quantity_multiplier="0.01",
            limit_price="60100",
        ),
        execution_fill(
            event_id=UUID("a5000000-0000-4000-8000-000000000004"),
            venue="BINANCE",
            venue_trade_id="T-20260715-0001",
            client_order_id=order,
            venue_order_id="V-20260715-0001",
            instrument="BTCUSDT-PERP.BINANCE",
            side="buy",
            quantity="1",
            price="60100",
            fee="0.6",
            currency="USDT",
            occurred_at="2026-07-15T07:59:00Z",
        ),
        event(
            "fill_voided",
            void_source,
            "2026-07-15T07:59:30Z",
            instrument="BTCUSDT-PERP.BINANCE",
            voided_venue_trade_id="T-20260715-0001",
            correction_id="C-20260715-0001",
            order_status_after="partially_filled",
            leaves_quantity_after="40",
            **void,
        ),
        fill_correction_fact(
            authority,
            fill_id="a6000000-0000-4000-8000-000000000001",
            venue="BINANCE",
            voided_venue_trade_id="T-20260715-0001",
            instrument="BTCUSDT-PERP.BINANCE",
            order_side="buy",
            last_px="60100",
            position_id="a7000000-0000-5000-8000-000000000001",
            source_event_id=void_source,
            correction_id="C-20260715-0001",
            occurred_at="2026-07-15T07:59:30Z",
            **void,
        ),
    ]
    batch = _batch(
        facts=facts,
        batch_id=LINEAGE_BATCH_ID,
        emitted_at="2026-07-15T08:00:00Z",
        source_seq_start=1,
        spec_id=SPEC_ID,
        spec_digest=SPEC_DIGEST,
        generation=1,
        capability_id=LINEAGE_CAPABILITY_ID,
        capability_manifest_digest=manifest_digest,
        identity=identity,
        instance_id=LINEAGE_INSTANCE_ID,
    )
    return {"capability_manifest": manifest, "batches": [batch]}


def _opening_release_boundary(identity: RunnerFactIdentity) -> dict[str, Any]:
    from custos.core.runner_opening_release_fact import opening_release_fact

    manifest = _capability_manifest(SPEC_ID, SPEC_DIGEST, opening_release=True)
    digest = _sha256(_canonical(manifest))
    authority = RunnerFactAuthority(
        tenant_id=TENANT_ID,
        trading_mode=MODE,
        runner_id=RUNNER_ID,
        deployment_instance_id=INSTANCE_ID,
        deployment_spec_id=SPEC_ID,
        deployment_spec_digest=SPEC_DIGEST,
        generation=7,
        strategy_id=STRATEGY_ID,
        capability_version_id=CAPABILITY_ID,
        capability_version=1,
        capability_manifest_digest=digest,
    )
    fact = opening_release_fact(
        authority=authority,
        release_id="90000000-0000-4000-8000-000000000001",
        release_command_event_id="90000000-0000-4000-8000-000000000002",
        basis_version_digest="f" * 64,
        outcome="refused",
        reason="inventory_unproven",
        amount="0",
        currency="USDT",
        observed_at=EMITTED_AT,
        account_inventory=unavailable_opening_inventory(authority, "binance"),
    )
    batch = _batch(
        facts=[fact],
        batch_id=UUID("60000000-0000-4000-8000-000000000016"),
        emitted_at=EMITTED_AT,
        source_seq_start=1,
        spec_id=SPEC_ID,
        spec_digest=SPEC_DIGEST,
        generation=7,
        capability_id=CAPABILITY_ID,
        capability_manifest_digest=digest,
        identity=identity,
    )
    return {"runtime_evidence": False, "capability_manifest": manifest, "batches": [batch]}


def _parity() -> dict[str, Any]:
    sources = {
        "RunnerValuationCheckpointFact.v1": "common-mark independent ledger valuation",
        "execution_fill": "Nautilus OrderFilled execution identity",
        "fill": "Nautilus OrderFilled settlement projection",
        "position_closed": "Nautilus PositionClosed realized PnL",
        "fee": "Nautilus OrderFilled commission",
        "period_closed": "runner settlement period timer",
        "equity_snapshot": "canonical portfolio equity snapshot",
        OPENING_RELEASE_FACT_KIND: "durable opening decision on a signed release command",
        "position_snapshot": "canonical trusted-mark position snapshot",
        "heartbeat": "runner observability cadence",
        "RunnerRuntimeLogFact.v1": "sanitized local deny reject and runtime diagnostics",
        "venue_ledger_snapshot_manifest": "authoritative venue ledger snapshot manifest",
        "venue_ledger_snapshot_chunk": "bounded authoritative venue ledger chunk",
        "reconciliation_period_closed": "completed reconciliation evidence period",
        "RunnerDeploymentLifecycleFact.v1": "local engine lifecycle observation",
        TERMINAL_VALUATION_KIND: "same-boundary valuation at a signed instance stop",
        ORDER_EVENT_KIND: "engine order events and runner order refusals",
        FILL_CORRECTION_KIND: "engine fill void of a fill this instance signed",
    }
    return {
        "schema_version": 1,
        "authority_coordinate": AUTHORITY_COORDINATE,
        "closed_fact_union": True,
        "unknown_fact_kind": "terminal_unsupported_contract",
        "unsigned_telemetry_fallback": False,
        "python_float_payload_allowed": False,
        "cross_language_numeric_policy": "integer-or-canonical-decimal-string",
        "local_deny_reject_fact_kind": "RunnerRuntimeLogFact.v1",
        "rows": [
            {
                "runtime_source": sources[kind],
                "fact_kind": kind,
                "capability_projector": projector,
                "signed_batch": "RunnerFactBatchV1",
                "canonical_owner_after_ingest": "arx",
            }
            for kind, projector in RUNNER_FACT_KIND_PROJECTORS.items()
        ],
    }


def build_assets() -> dict[Path, bytes]:
    private_key = Ed25519PrivateKey.from_private_bytes(PRIVATE_KEY_BYTES)
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    key_id = f"ed25519-{_sha256(public_key)[:32]}"
    identity = RunnerFactIdentity.from_private_bytes(PRIVATE_KEY_BYTES, key_id)
    manifest = _capability_manifest(SPEC_ID, SPEC_DIGEST)
    manifest_digest = _sha256(_canonical(manifest))
    capability_receipt = _capability_receipt(manifest, CAPABILITY_ID, key_id, public_key)
    golden = _batch(
        facts=_facts(manifest_digest),
        batch_id=BATCH_ID,
        emitted_at=EMITTED_AT,
        source_seq_start=1,
        spec_id=SPEC_ID,
        spec_digest=SPEC_DIGEST,
        generation=7,
        capability_id=CAPABILITY_ID,
        capability_manifest_digest=manifest_digest,
        identity=identity,
    )
    terminal_boundary = _terminal_boundary(
        golden, capability_manifest_digest=manifest_digest, identity=identity
    )
    lineage = _lineage(identity)
    opening = _opening_release_boundary(identity)
    union_kinds = (
        {fact["kind"] for fact in golden["facts"]}
        | {fact["kind"] for batch in terminal_boundary for fact in batch["facts"]}
        | {fact["kind"] for batch in lineage["batches"] for fact in batch["facts"]}
        | {fact["kind"] for batch in opening["batches"] for fact in batch["facts"]}
    )
    if union_kinds != set(RUNNER_FACT_KIND_PROJECTORS):
        raise RuntimeError("assets do not contain the closed RunnerFact kind union")
    signing_header = runner_fact_signing_header(golden)
    canonical_header = _canonical(signing_header)
    signing_preimage = runner_fact_signing_preimage(golden)
    signing_vector = {
        "schema_version": 1,
        "contract": "custos.runner_fact.batch-signing-preimage.v1",
        "authority_coordinate": AUTHORITY_COORDINATE,
        "signing_domain_base64": base64.b64encode(RUNNER_FACT_SIGNING_DOMAIN).decode("ascii"),
        "signing_header_fields": list(RUNNER_FACT_SIGNING_HEADER_FIELDS),
        "excluded_batch_fields": ["facts", "signature"],
        "canonical_json_rules": {
            "encoding": "UTF-8",
            "object_member_order": "ascending Unicode code point order",
            "array_order": "preserved",
            "item_separator": ",",
            "key_value_separator": ":",
            "whitespace": "none",
            "ensure_ascii": False,
            "allow_nan": False,
            "binary_float_allowed": False,
            "number_policy": "JSON integer or canonical decimal string",
            "string_escaping": (
                "JSON-escape control characters, quotation mark, and reverse solidus; "
                "emit all other Unicode as UTF-8"
            ),
            "trailing_newline": False,
        },
        "payload_digest": {
            "algorithm": "sha256",
            "formula": "sha256(canonical_json(facts))",
            "value": golden["payload_digest"],
        },
        "header": signing_header,
        "canonical_header_json_base64": base64.b64encode(canonical_header).decode("ascii"),
        "canonical_header_json_sha256": _sha256(canonical_header),
        "signing_preimage_formula": "DOMAIN || canonical_json(header)",
        "signing_preimage_base64": base64.b64encode(signing_preimage).decode("ascii"),
        "signing_preimage_sha256": _sha256(signing_preimage),
        "synthetic_signature": {
            "algorithm": "ed25519",
            "key_id": key_id,
            "public_key_base64": base64.b64encode(public_key).decode("ascii"),
            "signature_encoding": "base64url-unpadded",
            "signature_base64url_unpadded": golden["signature"],
        },
        "runtime_evidence": False,
    }

    schema = _schema()
    parity = _parity()
    objects = {
        SCHEMA_PATH: schema,
        GOLDEN_PATH: golden,
        CAPABILITY_MANIFEST_PATH: manifest,
        CAPABILITY_RECEIPT_PATH: capability_receipt,
        PARITY_PATH: parity,
        SIGNING_PREIMAGE_PATH: signing_vector,
        TERMINAL_BOUNDARY_PATH: terminal_boundary,
        LINEAGE_PATH: lineage,
        OPENING_RELEASE_PATH: opening,
    }
    assets: dict[Path, bytes] = {path: _pretty(value) for path, value in objects.items()}
    roles = {
        SCHEMA_PATH: "runner_fact_batch_schema",
        GOLDEN_PATH: "runner_fact_batch_golden",
        CAPABILITY_MANIFEST_PATH: "runner_fact_capability_manifest",
        CAPABILITY_RECEIPT_PATH: "runner_fact_capability_receipt_golden",
        PARITY_PATH: "runtime_event_fact_parity_matrix",
        SIGNING_PREIMAGE_PATH: "runner_fact_signing_preimage_golden",
        TERMINAL_BOUNDARY_PATH: "runner_fact_terminal_boundary_golden",
        LINEAGE_PATH: "runner_fact_lineage_golden",
        OPENING_RELEASE_PATH: "runner_fact_opening_release_golden",
    }
    index = {
        "asset_index_schema_version": 1,
        "authority_coordinate": AUTHORITY_COORDINATE,
        "status": "CANONICAL_V1_PENDING_CONSUMER_AND_RUNTIME_RECEIPTS",
        "contract_id": CONTRACT_ID,
        "contract_revision": CONTRACT_REVISION,
        "consumer_ready": False,
        "open_blockers": [
            "current_revision_strict_consumer_acceptance",
            "native_inventory_runtime_acceptance",
            "opening_release_protocol_and_process_fence",
        ],
        "runtime_rc": False,
        "real_runtime_round_trip_ready": False,
        "live_ready": False,
        "runtime_ready": False,
        "production_ready": False,
        "schema_version": RUNNER_FACT_SCHEMA_VERSION,
        "canonicalization": "utf8-json-sort-keys-compact-v1",
        "cross_language_numeric_policy": "integer-or-canonical-decimal-string",
        "signing_domain_base64": base64.b64encode(RUNNER_FACT_SIGNING_DOMAIN).decode("ascii"),
        "signing_header_fields": list(RUNNER_FACT_SIGNING_HEADER_FIELDS),
        "signing_header_excluded_batch_fields": ["facts", "signature"],
        "signing_preimage_formula": "DOMAIN || canonical_json(header)",
        "golden_subject": (
            f"crucible.runner.fact.v1.{golden['tenant_id']}."
            f"{golden['runner_id']}.{golden['trading_mode']}"
        ),
        "stream_identity_fields": [
            "tenant_id",
            "trading_mode",
            "runner_id",
            "deployment_instance_id",
        ],
        "signed_fencing_fields": [
            "deployment_spec_id",
            "deployment_spec_digest",
            "generation",
        ],
        "fact_kind_projectors": dict(RUNNER_FACT_KIND_PROJECTORS),
        "closed_fact_union_assets": [
            str(GOLDEN_PATH),
            str(TERMINAL_BOUNDARY_PATH),
            str(LINEAGE_PATH),
            str(OPENING_RELEASE_PATH),
        ],
        "synthetic_signature": {
            "algorithm": "ed25519",
            "key_id": key_id,
            "public_key_base64": base64.b64encode(public_key).decode("ascii"),
            "runtime_evidence": False,
        },
        "assets": [
            {
                "role": roles[path],
                "path": str(path),
                "sha256": _sha256(payload),
                "size_bytes": len(payload),
            }
            for path, payload in assets.items()
        ],
    }
    index_payload = _pretty(index)
    assets[INDEX_PATH] = index_payload
    # Recorded producer acceptance belongs to its original Git revision.
    # Regenerating current schemas must not rewrite that historical receipt.
    assets[RECEIPT_PATH] = (ROOT / RECEIPT_PATH).read_bytes()
    for path, payload in tuple(assets.items()):
        assets[path.with_name(path.name + ".sha256")] = _sidecar(path, payload)
    return assets


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    expected = build_assets()
    drift: list[str] = []
    for relative_path, payload in expected.items():
        path = ROOT / relative_path
        if args.check:
            if not path.is_file() or path.read_bytes() != payload:
                drift.append(str(relative_path))
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    if drift:
        print("RunnerFact candidate drift:", file=sys.stderr)
        for drift_path in drift:
            print(f"  - {drift_path}", file=sys.stderr)
        return 1
    if args.check:
        print("RunnerFact V1 authority assets are exact")
    else:
        print(f"generated {len(expected)} RunnerFact V1 authority assets")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
